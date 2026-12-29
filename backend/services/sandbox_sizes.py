"""The size of a sandbox, checked against its runner - the database side of
``backend/environments/sandbox_size.py``.

A runner has a default and a maximum for CPUs, memory and the ``/work`` space
(``sandbox_runners``); an environment asks for any of the three (NULL = the runner's default), a
service for CPUs (its memory is its own setting). This module:

- resolves the **effective size** of a record on the runner it runs on now (its own choice, else
  the current default), from that runner's defaults;
- **refuses, never clamps** (422, ``{code, field, message}`` naming the numbers) a size above the
  runner's maximum or outside the absolute bounds, and a work space that leaves under 768 MiB of the
  memory - when a record is saved, moved to another runner, imported from a definition, or started;
- finds the **records a change of a runner would leave too small** (lowering a maximum or a
  default, changing which runner is the default) so the change can be refused listing them (409).

The runner itself trusts the numbers CollHive sends and checks only the absolute bounds.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select

from backend.constants import SANDBOX_RUNNER_IN_USE_NAMED_MAX
from backend.db.models.configuration import McpServer
from backend.db.models.environments import ExecutionEnvironment, SandboxRunner
from backend.db.models.services import Service, ServiceRevision
from backend.environments.sandbox_size import (
    SIZE_FIELDS,
    TODAY,
    RunnerSizes,
    SandboxSize,
    bounds_refusal,
    cpus_text,
    daemons_refusal,
    effective_size,
    fit_refusal,
    implicit_sizes,
    memory_rule_refusal,
    mib_text,
)
from backend.schemas.sandbox_runners import SandboxRunnerUseRecord
from backend.schemas.service_daemons import daemons_memory_mib
from backend.services import sandbox_runners
from backend.services.errors import ConflictError, ValidationError


def sizes_of(row: SandboxRunner) -> RunnerSizes:
    return RunnerSizes(
        name=row.display_name,
        runner_id=str(row.id),
        default=SandboxSize(row.default_cpus, row.default_memory_mib, row.default_work_mib),
        maximum=SandboxSize(row.max_cpus, row.max_memory_mib, row.max_work_mib),
    )


async def runner_sizes_on(
    db, runner_id: UUID | None, *, lock_row: bool = False
) -> RunnerSizes | None:
    """The sizes of the runner *runner_id* (an effective id: None is the in-process dev runner
    with today's size and a memory maximum that follows the largest service, or no runner at all
    when there is none: None, the call itself says so). *lock_row*: take the runner's row
    ``FOR SHARE`` first, so a concurrent change of its sizes waits for this transaction (and this
    one waits for it, then reads what it left)."""
    if runner_id is None:
        implicit = sandbox_runners.implicit_endpoint()
        if implicit is None:
            return None
        return implicit_sizes(implicit.name, await sandbox_runners.largest_service_memory(db))
    row = await db.get(
        SandboxRunner,
        runner_id,
        with_for_update={"read": True} if lock_row else None,
        populate_existing=lock_row,
    )
    return sizes_of(row) if row is not None else None


async def runner_sizes(
    db, record_runner_id: UUID | None, *, lock: bool = False
) -> RunnerSizes | None:
    """The sizes of the runner a record with *record_runner_id* runs on now (its own choice, else
    the current default). With *lock* (a record being saved) the runner is held so its maximum
    cannot be lowered under the record meanwhile: a record following the default takes the
    default-change lock too (shared: saves do not queue behind each other, a change of the default
    waits for them)."""
    if lock and record_runner_id is None:
        await sandbox_runners.lock_default_shared(db)
    runner_id = await sandbox_runners.effective_runner_id(db, record_runner_id)
    return await runner_sizes_on(db, runner_id, lock_row=lock)


@dataclass(frozen=True)
class Asked:
    """What an environment (cpus, memory, work space) or a service (cpus, and its memory) asks
    for; None is "the runner's default"."""

    cpus: int | None = None
    memory_mib: int | None = None
    work_mib: int | None = None
    # An environment's daemons (their stored JSON): counted inside the sandbox, so the size must
    # leave room for them.
    daemons: tuple[Any, ...] = ()


def _resolved(sizes: RunnerSizes, asked: Asked) -> SandboxSize:
    return effective_size(
        sizes.default, cpus=asked.cpus, memory_mib=asked.memory_mib, work_mib=asked.work_mib
    )


def _range_refusal(asked: Asked) -> ValidationError | None:
    """The asked values outside the absolute bounds (a value left None is not judged here)."""
    probe = SandboxSize(
        asked.cpus if asked.cpus is not None else 1,
        asked.memory_mib if asked.memory_mib is not None else 1024,
        asked.work_mib if asked.work_mib is not None else 256,
    )
    found = bounds_refusal(probe)
    if found is None:
        return None
    field, message = found
    return sandbox_runners.refusal("size_out_of_range", field, message)


async def check_environment_size(
    db, *, name: str, runner_choice: UUID | None, asked: Asked
) -> SandboxSize | None:
    """Refuse (422) an environment's size the runner it runs on cannot give: outside the absolute
    bounds, above that runner's maximum, or a work space that leaves under 768 MiB of memory.
    Returns the effective size (None when there is no runner to judge it by)."""
    out_of_range = _range_refusal(asked)
    if out_of_range is not None:
        raise out_of_range
    sizes = await runner_sizes(db, runner_choice, lock=True)
    if sizes is None:
        # Nothing to judge the maximum by, but the memory rule holds whatever runs it.
        size = effective_size(
            TODAY, cpus=asked.cpus, memory_mib=asked.memory_mib, work_mib=asked.work_mib
        )
        rule = memory_rule_refusal(size)
        if rule is not None:
            raise sandbox_runners.refusal("work_space_too_large", "work_mib", f"«{name}»: {rule}")
        too_big = daemons_refusal(name, size, asked.daemons)
        if too_big is not None:
            raise sandbox_runners.refusal(too_big.code, too_big.field, too_big.message)
        return None
    size = _resolved(sizes, asked)
    found = fit_refusal(sizes, name, size, daemons=asked.daemons)
    if found is not None:
        raise sandbox_runners.refusal(
            found.code, found.field, found.message, runner_id=found.runner_id
        )
    return size


async def check_service_size(
    db, *, name: str, runner_choice: UUID | None, cpus: int | None, memory_mib: int
) -> int | None:
    """Refuse (422) a service's CPUs or memory the runner it runs on cannot give. Returns the
    effective CPUs (None when there is no runner to judge it by)."""
    out_of_range = _range_refusal(Asked(cpus=cpus))
    if out_of_range is not None:
        raise out_of_range
    sizes = await runner_sizes(db, runner_choice, lock=True)
    if sizes is None:
        return None
    cpus_now = sizes.default.cpus if cpus is None else cpus
    size = SandboxSize(cpus_now, memory_mib, sizes.default.work_mib)
    found = fit_refusal(sizes, name, size, check=("cpus", "memory_mib"))
    if found is not None:
        raise sandbox_runners.refusal(
            found.code, found.field, found.message, runner_id=found.runner_id
        )
    return cpus_now


# --- what a change of a runner would leave too small ---------------------------------------------


@dataclass(frozen=True)
class Misfit:
    kind: str  # "environment" | "service"
    id: UUID
    name: str
    reason: str


async def runner_misfits(
    db, row: SandboxRunner, new: RunnerSizes, *, with_followers: bool
) -> list[Misfit]:
    """The environments and services on *row* that would not fit *new* sizes: those that chose it,
    and - when *with_followers* (it is, or is becoming, the default) - those with no runner of
    their own. A record that asks for nothing follows the default and always fits."""

    def on_runner(column):
        if with_followers:
            return or_(column == row.id, column.is_(None))
        return column == row.id

    found: list[Misfit] = []
    envs = (
        await db.execute(
            select(
                ExecutionEnvironment.id,
                McpServer.display_name,
                ExecutionEnvironment.cpus,
                ExecutionEnvironment.memory_mib,
                ExecutionEnvironment.work_mib,
                ExecutionEnvironment.daemons,
            )
            .join(McpServer, McpServer.id == ExecutionEnvironment.id)
            .where(on_runner(ExecutionEnvironment.runner_id))
            .order_by(func.lower(McpServer.display_name), McpServer.id)
        )
    ).all()
    for env_id, name, cpus, memory_mib, work_mib, env_daemons in envs:
        asked = Asked(cpus, memory_mib, work_mib)
        problem = fit_refusal(
            new,
            name,
            _resolved(new, asked),
            advice=False,
            daemons=env_daemons,
        )
        if problem is not None:
            found.append(Misfit("environment", env_id, name, problem.message))
    services = (
        await db.execute(
            select(
                Service.id,
                McpServer.display_name,
                Service.cpus,
                Service.memory_mib,
                Service.daemons,
                ServiceRevision.daemons,
            )
            .join(McpServer, McpServer.id == Service.id)
            .outerjoin(ServiceRevision, ServiceRevision.id == Service.published_revision_id)
            .where(on_runner(Service.runner_id))
            .order_by(func.lower(McpServer.display_name), McpServer.id)
        )
    ).all()
    for service_id, name, cpus, memory_mib, draft_daemons, published_daemons in services:
        # The container the runner is asked for holds the daemons' memory too: the larger of the
        # draft's (what a publish would run) and the published revision's (what runs now).
        size = SandboxSize(
            new.default.cpus if cpus is None else cpus,
            memory_mib
            + max(daemons_memory_mib(draft_daemons), daemons_memory_mib(published_daemons)),
            new.default.work_mib,
        )
        problem = fit_refusal(new, name, size, check=("cpus", "memory_mib"), advice=False)
        if problem is not None:
            found.append(Misfit("service", service_id, name, problem.message))
    return found


def misfit_conflict(headline: str, misfits: list[Misfit]) -> ConflictError:
    """A 409 ``runner_too_small_for_records`` listing up to ``SANDBOX_RUNNER_IN_USE_NAMED_MAX``
    records, each with its numbers."""
    shown = misfits[:SANDBOX_RUNNER_IN_USE_NAMED_MAX]
    extra = len(misfits) - len(shown)
    lines = " ".join(m.reason for m in shown)
    message = f"{headline} {lines}" + (f" And {extra} more." if extra else "")
    return sandbox_runners.conflict(
        "runner_too_small_for_records",
        message,
        records=[
            SandboxRunnerUseRecord(kind=m.kind, id=m.id, display_name=m.name)  # type: ignore[arg-type]
            for m in shown
        ],
        more=extra,
    )


async def refuse_if_misfits(
    db, row: SandboxRunner, new: RunnerSizes, *, with_followers: bool, headline: str
) -> None:
    misfits = await runner_misfits(db, row, new, with_followers=with_followers)
    if misfits:
        raise misfit_conflict(headline, misfits)


# --- the runner's own sizes ----------------------------------------------------------------------


def checked_runner_sizes(name: str, default: SandboxSize, maximum: SandboxSize) -> RunnerSizes:
    """Validate a runner's sizes (422): each value inside the absolute bounds, each default at most
    its maximum, and the default memory and work space satisfying the memory rule."""
    for label, size in (("default", default), ("maximum", maximum)):
        found = bounds_refusal(size, field_prefix=f"{'default' if label == 'default' else 'max'}_")
        if found is not None:
            field, message = found
            raise sandbox_runners.refusal("size_out_of_range", field, message)
    for field in SIZE_FIELDS:
        if getattr(default, field) > getattr(maximum, field):
            what = {
                "cpus": cpus_text,
                "memory_mib": mib_text,
                "work_mib": mib_text,
            }[field]
            label = {"cpus": "CPUs", "memory_mib": "memory", "work_mib": "work space"}[field]
            raise sandbox_runners.refusal(
                "default_above_maximum",
                f"default_{field}",
                f"The default {label} ({what(getattr(default, field))}) cannot be above the "
                f"maximum ({what(getattr(maximum, field))}).",
            )
    rule = memory_rule_refusal(default)
    if rule is not None:
        raise sandbox_runners.refusal(
            "work_space_too_large", "default_work_mib", f"The default size: {rule}"
        )
    return RunnerSizes(name=name, default=default, maximum=maximum)


# --- at start ------------------------------------------------------------------------------------


async def environment_start_size(
    db, *, name: str, runner_id: UUID | None, asked: Asked
) -> tuple[SandboxSize | None, str | None]:
    """``(size, None)`` the sandbox of an environment that asks for *asked* starts with on the
    runner *runner_id* (the effective one, resolved once by the caller and used for the start
    too), else ``(None, refusal)`` when that runner cannot give it - checked once more at start,
    because a runner can be lowered or changed after the environment was saved (a started sandbox
    is never smaller than configured). ``(None, None)`` when there is no runner to judge by (the
    start fails on its own)."""
    sizes = await runner_sizes_on(db, runner_id)
    if sizes is None:
        return None, None
    size = _resolved(sizes, asked)
    # No advice: the caller words what happens next (an employee is told to ask an
    # administrator; an admin's test run adds where to raise the maximum).
    found = fit_refusal(sizes, name, size, advice=False, daemons=asked.daemons)
    if found is not None:
        return None, found.message
    return size, None


async def service_start_cpus(
    db, *, name: str, runner_choice: UUID | None, cpus: int | None, memory_mib: int
) -> tuple[int | None, str | None]:
    """``environment_start_size`` for a service container: ``(CPUs, None)`` or the refusal."""
    sizes = await runner_sizes(db, runner_choice)
    if sizes is None:
        return None, None
    now = sizes.default.cpus if cpus is None else cpus
    found = fit_refusal(
        sizes,
        name,
        SandboxSize(now, memory_mib, sizes.default.work_mib),
        check=("cpus", "memory_mib"),
        advice=False,
    )
    if found is not None:
        return None, found.message
    return now, None
