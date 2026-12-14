"""GPU sandboxes, checked against their runner - the database side of
``backend/environments/sandbox_gpu.py``.

An environment asks for a GPU (``execution_environments.gpu``: ``none | any | nvidia | amd |
intel``). It is allowed only on a runner that is **dedicated** to GPU sandboxes
(``sandbox_runners.dedicated``, an admin flag) and whose last health check **reported** a matching
GPU (``sandbox_runners.gpus``). This module:

- **refuses** (422, ``{code, field, message}`` naming the reason) an environment that asks for a
  GPU the runner it runs on cannot give - when the environment is saved, moved to another runner,
  imported or updated from a definition, or started;
- finds the **environments a change of a runner would leave without a GPU** (clearing its
  dedicated flag, making it the default for the environments that follow the default) so the
  change can be refused listing them (409);
- stores the GPU report a health check brought, and renders it for the admin page (naming the
  environment that holds each GPU).

The runner itself picks a free GPU and answers ``gpu_busy`` when none is: that refusal is the
runner's, never queued.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, or_, select

from backend.constants import SANDBOX_RUNNER_IN_USE_NAMED_MAX, EnvironmentGpu
from backend.db.models.configuration import McpServer
from backend.db.models.environments import ExecutionEnvironment, SandboxRunner
from backend.environments.sandbox_gpu import RunnerGpus, gpu_refusal, kind_text, matching
from backend.schemas.sandbox_runners import (
    SandboxRunnerGpu,
    SandboxRunnerGpuHolder,
    SandboxRunnerUseRecord,
)
from backend.services import sandbox_runners
from backend.services._session import session
from backend.services.errors import ConflictError, ValidationError


def gpus_of(row: SandboxRunner) -> RunnerGpus:
    return RunnerGpus(
        name=row.display_name, dedicated=bool(row.dedicated), gpus=tuple(row.gpus or ())
    )


async def runner_gpus_on(
    db, runner_id: UUID | None, *, lock_row: bool = False
) -> RunnerGpus | None:
    """What the runner *runner_id* (an effective id) offers for GPU sandboxes. None is the
    in-process dev runner: never dedicated, so it offers none; no runner at all is None too (the
    caller says so). *lock_row*: take the row ``FOR SHARE``, so a concurrent change of its
    dedicated flag waits for this transaction."""
    if runner_id is None:
        implicit = sandbox_runners.implicit_endpoint()
        return RunnerGpus(implicit.name, dedicated=False) if implicit is not None else None
    row = await db.get(
        SandboxRunner,
        runner_id,
        with_for_update={"read": True} if lock_row else None,
        populate_existing=lock_row,
    )
    return gpus_of(row) if row is not None else None


def _no_runner() -> ValidationError:
    return sandbox_runners.refusal(
        "runner_not_dedicated",
        "gpu",
        "A GPU sandbox needs a sandbox runner dedicated to GPU sandboxes, and there is none.",
    )


async def check_environment_gpu(
    db, *, runner_choice: UUID | None, gpu: str, lock: bool = True
) -> None:
    """Refuse (422) an environment asking for *gpu* on the runner it runs on (its own choice,
    else the current default) when that runner is not dedicated to GPU sandboxes or reports no
    matching GPU. Nothing for ``none``. With *lock* (a record being saved) the runner's row is
    held so its flag cannot be cleared meanwhile, and a record following the default takes the
    default-change lock (shared) too."""
    if gpu == EnvironmentGpu.NONE:
        return
    if lock and runner_choice is None:
        await sandbox_runners.lock_default_shared(db)
    runner_id = await sandbox_runners.effective_runner_id(db, runner_choice)
    runner = await runner_gpus_on(db, runner_id, lock_row=lock)
    if runner is None:
        raise _no_runner()
    found = gpu_refusal(runner, gpu)
    if found is not None:
        raise sandbox_runners.refusal(found.code, found.field, found.message)


async def environment_start_gpu(db, *, runner_id: UUID | None, gpu: str) -> str | None:
    """The refusal message when an environment asking for *gpu* cannot start on *runner_id* (the
    effective runner the caller starts it on) now - a runner can lose its flag or its GPU after
    the environment was saved - else None."""
    if gpu == EnvironmentGpu.NONE:
        return None
    runner = await runner_gpus_on(db, runner_id)
    if runner is None:
        return _no_runner().message
    found = gpu_refusal(runner, gpu)
    return found.message if found is not None else None


# --- what a change of a runner would leave without a GPU ------------------------------------


async def runner_gpu_misfits(
    db,
    row: SandboxRunner,
    after: RunnerGpus,
    *,
    with_followers: bool,
    judge_report: bool = True,
) -> list[tuple[UUID, str, str]]:
    """``(id, name, reason)`` of the environments on *row* that ask for a GPU and would not get it
    on *after*: those that chose it and, when *with_followers* (it is, or is becoming, the
    default), those with no runner of their own."""
    on_runner = (
        or_(ExecutionEnvironment.runner_id == row.id, ExecutionEnvironment.runner_id.is_(None))
        if with_followers
        else ExecutionEnvironment.runner_id == row.id
    )
    asking = (
        await db.execute(
            select(ExecutionEnvironment.id, McpServer.display_name, ExecutionEnvironment.gpu)
            .join(McpServer, McpServer.id == ExecutionEnvironment.id)
            .where(on_runner, ExecutionEnvironment.gpu != EnvironmentGpu.NONE.value)
            .order_by(func.lower(McpServer.display_name), McpServer.id)
        )
    ).all()
    found = []
    for env_id, name, gpu in asking:
        refusal = gpu_refusal(after, gpu, judge_report=judge_report)
        if refusal is not None:
            found.append((env_id, name, refusal.message))
    return found


def misfit_conflict(headline: str, misfits: list[tuple[UUID, str, str]]) -> ConflictError:
    """A 409 ``runner_needed_for_gpu`` listing up to ``SANDBOX_RUNNER_IN_USE_NAMED_MAX``
    environments (``records``, each a link) and how many more."""
    shown = misfits[:SANDBOX_RUNNER_IN_USE_NAMED_MAX]
    extra = len(misfits) - len(shown)
    names = ", ".join(f"«{name}»" for _i, name, _r in shown)
    message = f"{headline} Environments that ask for a GPU: {names}" + (
        f" and {extra} more." if extra else "."
    )
    return sandbox_runners.conflict(
        "runner_needed_for_gpu",
        message,
        records=[
            SandboxRunnerUseRecord(kind="environment", id=i, display_name=n) for i, n, _r in shown
        ],
        more=extra,
    )


async def refuse_if_misfits(
    db,
    row: SandboxRunner,
    after: RunnerGpus,
    *,
    with_followers: bool,
    headline: str,
    judge_report: bool = True,
) -> None:
    misfits = await runner_gpu_misfits(
        db, row, after, with_followers=with_followers, judge_report=judge_report
    )
    if misfits:
        raise misfit_conflict(headline, misfits)


async def busy_message(runner_id: UUID | None, gpu: str) -> str:
    """The line for a start refused because every GPU is in use, composed here from the runner's
    name and its stored GPU report (never the runner's own text): "All 2 GPUs on «Render box» are
    in use; try again when a session ends.", "The only NVIDIA GPU on «…» is in use; …"""
    async with session() as db:
        runner = await runner_gpus_on(db, runner_id)
    name = f"«{runner.name}»" if runner is not None else "the runner"
    count = len(matching(runner, gpu)) if runner is not None else 0
    kind = kind_text(gpu)
    tail = "try again when a session ends."
    if count == 1:
        return f"The only {kind} on {name} is in use; {tail}"
    if count > 1:
        return f"All {count} {kind}s on {name} are in use; {tail}"
    return f"Every {kind} on {name} is in use; {tail}"


# --- the report ---------------------------------------------------------------------------


async def render_report(db, row: SandboxRunner) -> list[SandboxRunnerGpu]:
    """The stored report for the admin page, each GPU naming the environment that holds it."""
    stored = list(row.gpus or ())
    holder_ids: set[UUID] = set()
    for gpu in stored:
        raw = (gpu.get("held_by") or {}).get("environment_id")
        try:
            holder_ids.add(UUID(str(raw)))
        except (TypeError, ValueError):
            pass
    names: dict[UUID, str] = {}
    if holder_ids:
        names = dict(
            (
                await db.execute(
                    select(McpServer.id, McpServer.display_name).where(McpServer.id.in_(holder_ids))
                )
            ).all()
        )
    out = []
    for gpu in stored:
        held = gpu.get("held_by")
        holder = None
        if held:
            try:
                env_id: UUID | None = UUID(str(held.get("environment_id")))
            except (TypeError, ValueError):
                env_id = None
            holder = SandboxRunnerGpuHolder(
                environment_id=env_id,
                environment_name=names.get(env_id) if env_id is not None else None,
            )
        out.append(
            SandboxRunnerGpu(
                id=str(gpu.get("id")),
                vendor=gpu.get("vendor"),
                model=str(gpu.get("model") or ""),
                memory_mib=gpu.get("memory_mib"),
                in_use_by=holder,
            )
        )
    return out
