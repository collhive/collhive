"""The orchestrator loop (topology decision 2026-10-12).

`WORKER_ROLES=orchestrator` (`PROCESS_ROLE=worker`), and in-process in `all`
(`make dev`). It runs the environment jobs queued in Postgres — image builds
(`environment_builds`) and test runs (`environment_tests`) — through the
sandbox runner, the one hop to Docker
(`backend/sandbox_runner/client.py`; nothing here imports the runner's server
side or a Docker client).

Each pass: fail the stale jobs (a running job whose heartbeat stopped for
`ORCHESTRATOR_JOB_STALE_SECONDS` — its worker died), then claim the oldest
queued build — or, with none, the oldest queued test run — (`FOR UPDATE
SKIP LOCKED`, so N orchestrators share the queue) and run it; sleep
`ORCHESTRATOR_POLL_INTERVAL_SECONDS` only when nothing was queued. One job
at a time per process.

A test run (the test button): (1) the image of the definition
it snapshotted at its claim — built inline when it is not ready (claiming
the queued build, or queueing one), or waited for while another
orchestrator builds it; (2) a throwaway sandbox with a short lease;
(3) every declared tool's argv[0] (its template's first item, always a
literal token, never a group) must be an executable file — by its path,
or in a $PATH directory (a shell builtin or keyword with no binary fails:
tools run without a shell);
(4) the built-ins'
smoke checks — `exec` runs `true` when it is enabled, and a `write_file`
+ `read_file` round trip under `/work`; (5) the sandbox is ALWAYS deleted,
whatever happened in (3)-(4). The run passes iff every check did.

**No database transaction is held across a runner call**: every
database step is its own service call (`backend/services/environment_builds.py`)
that commits and closes before the runner is called, and the job's heartbeat
is stamped by a separate short call every `ORCHESTRATOR_HEARTBEAT_INTERVAL_SECONDS`
while the runner works.

After a build succeeds, the environment's earlier images (other hashes) are
removed through `DELETE /images/{tag}` — never the current hash's, and none
when the finished build's hash is no longer current; one a sandbox still
uses (409) is left for a later build or the runner's own unused-image prune.

The runner's prune can remove an image Postgres still calls ready. Two
paths keep `image_status` truthful: `start_sandbox` — THE
way to start a sandbox, for the test run now and the session start next —
marks the image gone and rebuilds once when the runner says it is not on
the host; and `reconcile_images`, every
`ORCHESTRATOR_IMAGE_RECONCILE_INTERVAL_SECONDS`, marks every ready build
whose tag the runner no longer lists.

Service tool extraction: after builds and tests the
loop claims the oldest queued `service_revisions` row (`run_extraction`): (1)
the revision's image, through `start_sandbox`; (2) a sandbox with NO network, a
short lease and `session_id` `extract-<revision id>`; (3) the revision's frozen
source written to `/work/service.py` (or `.mjs`); (4) the shim's list mode run
there, as the sandbox user, with a timeout and the runner's output cap; (5) its
document validated (`backend/environments/service_tools.py`) and stored on the
revision, or a one-line error; (6) the sandbox ALWAYS deleted. The stale rule,
the heartbeat and the cancelled-worker record are the builds'. Every
`ORCHESTRATOR_REVISION_RECONCILE_INTERVAL_SECONDS` (and at start) the loop
queues a revision for each service that has none for its current source and
image (`reconcile_revision_queue`).

A cancelled job (the worker stopping) records itself failed, shielded,
before the cancellation propagates — never left `running` for the stale rule.

Sessions: every `ENVIRONMENT_SESSION_RECONCILE_INTERVAL_SECONDS`
the loop reconciles `environment_sessions` with the runner's sandboxes, both
ways (`reconcile_sessions`): live rows whose sandbox is gone end, sandboxes
no live row names are deleted, and so are the sessions of finished
automation runs and of starts that died.

Service containers are reconciled in the same pass
(`reconcile_service_containers`): live rows whose sandbox the runner no longer
lists end (the lease's `idle` / `lifetime`, else `gone`), dead starts end
`start_failed`, and a sandbox labelled as this installation's container that
has no row at all is deleted.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from backend.constants import (
    ENVIRONMENT_BUILD_TIMEOUT_SECONDS,
    ENVIRONMENT_SESSION_RECONCILE_INTERVAL_SECONDS,
    ENVIRONMENT_SESSION_STARTING_STALE_SECONDS,
    ENVIRONMENT_TEST_CHECK_TIMEOUT_SECONDS,
    ENVIRONMENT_TEST_DETAIL_MAX_CHARS,
    ENVIRONMENT_TEST_SANDBOX_IDLE_TTL_SECONDS,
    ENVIRONMENT_TEST_SANDBOX_MAX_LIFETIME_SECONDS,
    ENVIRONMENT_TEST_SMOKE_FILE,
    ENVIRONMENT_WORK_DIR,
    ORCHESTRATOR_BUILD_WAIT_POLL_SECONDS,
    ORCHESTRATOR_HEARTBEAT_INTERVAL_SECONDS,
    ORCHESTRATOR_IMAGE_RECONCILE_INTERVAL_SECONDS,
    ORCHESTRATOR_JOB_STALE_SECONDS,
    ORCHESTRATOR_POLL_INTERVAL_SECONDS,
    ORCHESTRATOR_REVISION_RECONCILE_INTERVAL_SECONDS,
    SERVICE_CONTAINER_LABEL_PREFIX,
    SERVICE_LAUNCH_JSON_FILE,
    SERVICE_LIST_COMMANDS,
    SERVICE_SOURCE_FILE_NODE,
    SERVICE_SOURCE_FILE_PYTHON,
    SERVICE_TOOL_EXTRACT_SANDBOX_IDLE_TTL_SECONDS,
    SERVICE_TOOL_EXTRACT_SANDBOX_MAX_LIFETIME_SECONDS,
    SERVICE_TOOL_EXTRACT_TIMEOUT_SECONDS,
)
from backend.db.constants import (
    EnvironmentSessionEndReason,
    ServiceContainerEndReason,
    ServiceRuntime,
)
from backend.environments import secret_inputs
from backend.environments.install_output import InstalledPackages
from backend.environments.network_allowlist import egress_request
from backend.environments.sandbox_size import RAISE_MAXIMUM_ADVICE, SandboxSize
from backend.environments.service_helpers import write_helper_files
from backend.environments.service_tools import (
    ListedService,
    ToolExtractionError,
    interpret_list,
    one_line,
    stderr_tail,
)
from backend.environments.stdio_mcp_spec import launch_json_bytes
from backend.sandbox_runner.client import (
    SandboxImageMissingClientError,
    SandboxRunnerClient,
    SandboxRunnerError,
    SandboxRunnerNotConfiguredError,
    SandboxRunnerRequestError,
)
from backend.sandbox_runner.schemas import (
    BuildImageRequest,
    CreateSandboxRequest,
    EgressRequest,
    SandboxInfo,
    ServiceSandbox,
)
from backend.schemas.execution_environments import EnvironmentTestCheck
from backend.services import definition_settings
from backend.services import environment_builds as builds
from backend.services import environment_sessions as sessions
from backend.services import environment_tests as tests
from backend.services import sandbox_runners as runners
from backend.services import service_containers as containers
from backend.services import service_revisions as revisions

logger = logging.getLogger(__name__)

#: How a job gets the client for the runner it runs on: given the runner's id (None:
#: the implicit dev runner), the client - or an awaitable of it. The default asks the runner
#: registry (fails closed for a disabled runner); the sweeps' asks it with a disabled runner
#: allowed (a disabled runner still gets its sweeps). Tests pass a function of their own.
ClientFactory = Callable[[UUID | None], SandboxRunnerClient | Awaitable[SandboxRunnerClient]]


async def default_client_factory(runner_id: UUID | None) -> SandboxRunnerClient:
    return await runners.client_for_recorded(runner_id, allow_disabled=False)


async def sweep_client_factory(runner_id: UUID | None) -> SandboxRunnerClient:
    return await runners.client_for_recorded(runner_id, allow_disabled=True)


async def _client(client_factory: ClientFactory, runner_id: UUID | None) -> SandboxRunnerClient:
    made = client_factory(runner_id)
    return await made if inspect.isawaitable(made) else made


UNEXPECTED_ERROR = "The orchestrator failed unexpectedly while running this job (see its log)."
STOPPED_ERROR = (
    "The orchestrator stopped while running this job (its worker shut down). Run it again."
)


def _text(value: str | None) -> str | None:
    # Postgres TEXT cannot hold NUL; a build log can.
    return value.replace("\x00", "") if value is not None else None


@asynccontextmanager
async def heartbeat(
    stamp: Callable[[UUID], Awaitable[None]],
    job_id: UUID,
    interval: float = ORCHESTRATOR_HEARTBEAT_INTERVAL_SECONDS,
) -> AsyncIterator[None]:
    """Stamp *job_id*'s heartbeat every *interval* seconds while the block
    runs (the claim stamped the first one)."""

    async def beat() -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await stamp(job_id)
            except Exception:  # noqa: BLE001 - a missed beat is retried next interval
                logger.warning("could not stamp the heartbeat of job %s", job_id, exc_info=True)

    task = asyncio.create_task(beat(), name=f"heartbeat-{job_id}")
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def _remove_previous_images(
    claimed: builds.ClaimedBuild, client: SandboxRunnerClient
) -> None:
    for image in await builds.images_to_remove(
        claimed.environment_id, claimed.image_hash, claimed.runner_id
    ):
        try:
            await client.remove_image(image.tag)
        except SandboxRunnerRequestError as exc:
            if exc.status_code == 409:
                logger.info("image %s is still in use; left for later", image.tag)
                continue
            if exc.status_code != 404:
                logger.warning("could not remove image %s: %s", image.tag, exc)
                continue
        except SandboxRunnerError as exc:
            logger.warning("could not remove image %s: %s", image.tag, exc)
            continue
        await builds.mark_images_removed(image.build_ids)
        logger.info("removed the earlier image %s", image.tag)


async def _runner_error_text(claimed: builds.ClaimedBuild, exc: SandboxRunnerError) -> str:
    """The runner's refusal as the build records it. A build-time files request the runner
    refuses for its image hash means the runner's CollHive differs from this one's:
    name the runner and say so, instead of a bare validation line."""
    stale_runner = (
        isinstance(exc, SandboxRunnerRequestError)
        and exc.status_code == 422
        # An older runner refuses a service image with files before it checks the hash, and an
        # older one refuses the helper files it does not know (an unknown field) or their hash.
        and (
            (
                claimed.files
                and (
                    "image_hash" in str(exc)
                    or "a service image has no build-time files" in str(exc)
                )
            )
            or (claimed.helper_files and ("helpers" in str(exc) or "image_hash" in str(exc)))
            or (
                getattr(claimed, "daemons", None)
                and ("daemons" in str(exc) or "image_hash" in str(exc))
            )
            or (
                getattr(claimed, "settings", None)
                and ("settings" in str(exc) or "image_hash" in str(exc))
            )
        )
    )
    if stale_runner:
        name = "?"
        try:
            if claimed.runner_id is not None:
                name = (await runners.get_runner(claimed.runner_id)).display_name
        except Exception:  # noqa: BLE001 - the name is only for the message
            logger.warning("could not read the runner's name for a build error", exc_info=True)
        what = (
            "build-time files"
            if claimed.files
            else "helper files"
            if claimed.helper_files
            else "daemons"
            if getattr(claimed, "daemons", None)
            else "settings"
        )
        return (
            f"The sandbox runner \u00ab{name}\u00bb runs a different CollHive version (its "
            f"{what} code differs); update it."
        )
    return str(exc)


async def run_build(
    claimed: builds.ClaimedBuild, client_factory: ClientFactory = default_client_factory
) -> bool:
    """Run one claimed build through the runner it belongs to (``claimed.runner_id``) and record its
    outcome.
    True when it succeeded. Never raises for a runner or build failure: the
    build row records it."""
    client: SandboxRunnerClient | None = None
    try:
        async with heartbeat(builds.heartbeat_build, claimed.id):
            client = await _client(client_factory, claimed.runner_id)
            response = await client.build_image(
                BuildImageRequest(
                    environment_id=str(claimed.environment_id),
                    image_hash=claimed.image_hash,
                    base_image=claimed.base_image,
                    packages=list(claimed.packages),
                    python_enabled=claimed.python_enabled,
                    node_enabled=claimed.node_enabled,
                    pip_packages=list(claimed.pip_packages),
                    npm_packages=list(claimed.npm_packages),
                    allow_install_scripts=claimed.allow_install_scripts,
                    files=[dict(f) for f in claimed.files],
                    helpers=[dict(h) for h in claimed.helper_files],
                    daemons=[dict(d) for d in claimed.daemons],
                    settings=[dict(d) for d in claimed.settings],
                    service_runtime_version=claimed.service_runtime_version,
                    mcp_program=claimed.mcp_program,
                )
            )
    except SandboxRunnerError as exc:
        await builds.finish_build(
            claimed.id, succeeded=False, log_tail=None, error=await _runner_error_text(claimed, exc)
        )
        return False
    except asyncio.CancelledError:
        # The worker is stopping: record it now (shielded, so the write
        # survives the cancellation) instead of leaving the build `running`
        # for the stale rule; then stop.
        await asyncio.shield(
            builds.finish_build(
                claimed.id,
                succeeded=False,
                log_tail=None,
                error=STOPPED_ERROR,
                interrupted=True,
            )
        )
        raise
    except Exception:
        logger.exception("build %s failed unexpectedly", claimed.id)
        await builds.finish_build(
            claimed.id, succeeded=False, log_tail=None, error=UNEXPECTED_ERROR
        )
        return False
    succeeded = response.outcome == "succeeded"
    recorded = await builds.finish_build(
        claimed.id,
        succeeded=succeeded,
        log_tail=_text(response.log_tail),
        error=_text(response.error),
        image_id=response.image_id,
        installed=InstalledPackages.from_json(response.installed),
    )
    if not recorded:
        logger.warning("build %s finished after the stale rule failed it", claimed.id)
        return False
    logger.info(
        "build %s of %s %s %s",
        claimed.id,
        "environment" if claimed.service_runtime_version is None else "service",
        claimed.environment_id,
        "succeeded" if succeeded else f"failed: {response.error}",
    )
    if succeeded and client is not None:
        await _remove_previous_images(claimed, client)
    return succeeded


async def fail_stale_jobs() -> None:
    for build_id in await builds.fail_stale_builds():
        logger.warning("build %s was abandoned by its worker; marked failed", build_id)
    for test_id in await tests.fail_stale_tests():
        logger.warning("test run %s was abandoned by its worker; marked failed", test_id)
    for revision_id in await revisions.fail_stale_revisions():
        logger.warning("revision %s was abandoned by its worker; marked failed", revision_id)


# --- starting a sandbox on a ready image (the test run; the session start) ---------------


class EnvironmentUnavailableError(Exception):
    """The environment's sandbox cannot be started (no image, the runner
    refused); `str()` is the reason, fit for an admin or a tool error."""


class ImageDefinition(Protocol):
    """What an image is built from — a test run's snapshot (`ClaimedTest`)
    or a session's environment."""

    environment_id: UUID
    image_hash: str
    base_image: str
    packages: tuple[str, ...]
    python_enabled: bool
    node_enabled: bool
    pip_packages: tuple[str, ...]
    npm_packages: tuple[str, ...]
    allow_install_scripts: bool
    # The pinned build-time files (part of the image hash).
    files: tuple[dict[str, Any], ...]
    # The helper files (part of a workspace's image hash).
    helper_files: tuple[dict[str, Any], ...]
    # The daemons (part of a workspace's image hash).
    daemons: tuple[dict[str, Any], ...]
    requested_by: UUID | None


def _clip(text: str) -> str:
    text = text.strip()
    if len(text) <= ENVIRONMENT_TEST_DETAIL_MAX_CHARS:
        return text
    return text[:ENVIRONMENT_TEST_DETAIL_MAX_CHARS] + "…"


async def _ensure_image(
    definition: ImageDefinition,
    runner_id: UUID | None,
    client_factory: ClientFactory,
    *,
    poll: float = ORCHESTRATOR_BUILD_WAIT_POLL_SECONDS,
    build_inline: bool = True,
    failed_since: datetime | None = None,
) -> builds.HashImage:
    """The ready image of *definition* ON *runner_id* (an image lives on one runner's daemon): built
    here when it is not (claiming
    its queued build, or queueing one), or waited for while another
    orchestrator builds it. Raises `EnvironmentUnavailableError` when the
    image cannot be had — after this call's own build attempt failed.

    *build_inline* False (a session start in a chat turn): never build
    here — a build cancelled with the turn would be recorded failed. A
    missing image is queued for the orchestrator loop and waited for; a
    failed one is refused at once (an admin fixes and rebuilds it).

    *failed_since* (a service revision's queueing time): a failed build of
    this hash that finished AFTER it is this caller's answer - refused at
    once, naming that build, instead of building the same image again. A
    failure from before it (an admin fixed the cause since) is rebuilt
    once, as ever. A build that was interrupted (worker stopped, stale,
    superseded) never counts: it says nothing about the image."""
    attempted = False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ENVIRONMENT_BUILD_TIMEOUT_SECONDS + 2 * ORCHESTRATOR_JOB_STALE_SECONDS
    while True:
        image = await builds.hash_image(definition.environment_id, definition.image_hash, runner_id)
        if image.state == "ready":
            return image
        if image.state == "failed" and (
            attempted
            or not build_inline
            or (
                failed_since is not None
                and not image.interrupted
                and image.finished_at is not None
                and image.finished_at >= failed_since
            )
        ):
            # Naming the build lets the admin find its log; a revision of a
            # service is told which one answered it.
            where = f" (build {image.build_id})" if failed_since is not None else ""
            raise EnvironmentUnavailableError(f"The image build failed: {image.error}{where}")
        if image.state in ("none", "failed"):
            attempted = True
            await builds.queue_build_of(
                definition.environment_id,
                definition=definition,
                requested_by=definition.requested_by,
                runner_id=runner_id,
            )
            continue
        if image.state == "queued" and build_inline:
            build = await builds.claim_build(image.build_id)
            if build is not None:
                attempted = True
                await run_build(build, client_factory)
                continue
        # Running in another orchestrator (or claimed by one just now): wait.
        attempted = True
        if loop.time() > deadline:
            raise EnvironmentUnavailableError("Timed out waiting for the image build.")
        await asyncio.sleep(poll)
        await fail_stale_jobs()


def _size_fields(size: SandboxSize | None) -> dict[str, int]:
    if size is None:
        return {}
    return {"cpus": size.cpus, "memory_mib": size.memory_mib, "work_mib": size.work_mib}


async def _daemons_with_settings(
    definition: Any, service: Any
) -> tuple[list[dict[str, Any]] | None, str | None, dict[str, str] | None]:
    """The workspace's daemons as the runner is told them, and what they start with that is not
    in their definition: ``(daemons, stdin, env)``. The settings the definition declares go in
    the create request and stay in the runner's memory, never in a container label (a long value
    would overflow the daemon's label, and a label is readable by anyone who can inspect the
    container): each ordinary setting a ``COLLHIVE_SETTING_<NAME>`` variable of every daemon's
    start environment (*env*), and the secret settings
    ``{"collhive_stdin": 1, "secrets": {...}}`` on each daemon's start stdin (base64; never in the
    environment). A service's daemons are its revision's and get neither here. Read now, so a
    daemon starts with the values the admin has set at that moment; a change reaches it in the
    next session."""
    if service is not None:
        return None, None, None
    started = [dict(d) for d in (getattr(definition, "daemons", None) or ())]
    if not started:
        return None, None, None
    if not getattr(definition, "settings", None):
        return started, None, None
    resolved = await definition_settings.resolve(definition.environment_id)
    stdin = (
        base64.b64encode(secret_inputs.stdin_document({}, resolved.secrets)).decode()
        if resolved.secrets
        else None
    )
    return started, stdin, resolved.env or None


async def start_sandbox(
    definition: ImageDefinition,
    *,
    runner_id: UUID | None,
    session_id: str,
    idle_ttl: int,
    max_lifetime: int,
    internet_access: bool,
    client_factory: ClientFactory = default_client_factory,
    build_inline: bool = True,
    failed_since: datetime | None = None,
    egress: EgressRequest | None = None,
    service: ServiceSandbox | None = None,
    size: SandboxSize | None = None,
    gpu: str = "none",
) -> tuple[SandboxRunnerClient, SandboxInfo, builds.HashImage]:
    """THE way to start a sandbox of an environment (the test run, and the
    sessions), on *runner_id* (required: a caller names the runner it means; the
    image is built on it, and a disabled runner fails closed): ensure its image is ready
    (building it if needed — or, with
    *build_inline* False, having the orchestrator loop build it; see
    `_ensure_image`), then create the sandbox. When the runner answers that the image
    is not on the Docker host (its unused-image prune removed it), the
    image is marked gone in Postgres — `image_status` stops saying `ready`
    — and rebuilt, once. Raises
    `EnvironmentUnavailableError`; the caller owns deleting the sandbox.

    *internet_access* is the environment row's flag, required so no caller can forget it: true puts
    the sandbox
    on its own network behind the egress proxy, and the runner refuses the
    start when it has no proxy ("Internet access needs the egress proxy:
    …"), never falling back to an open network."""
    daemons, daemon_stdin, daemon_env = await _daemons_with_settings(definition, service)
    for attempt in range(2):
        image = await _ensure_image(
            definition,
            runner_id,
            client_factory,
            build_inline=build_inline,
            failed_since=failed_since,
        )
        try:
            client = await _client(client_factory, runner_id)
            sandbox = await client.create_sandbox(
                CreateSandboxRequest(
                    environment_id=str(definition.environment_id),
                    definition_hash=definition.image_hash,
                    session_id=session_id,
                    idle_ttl=idle_ttl,
                    max_lifetime=max_lifetime,
                    internet_access=internet_access,
                    egress=egress,
                    service=service,
                    # An environment sandbox's size; None is today's. A
                    # service's CPUs are in `service`.
                    **_size_fields(size),
                    # The GPU an environment sandbox asks for: none, any or a vendor.
                    # The runner picks a free one, or refuses the start as busy.
                    gpu=gpu,
                    # An environment's daemons, started with its sandbox; a service's are in
                    # `service`. Sent only when there are some.
                    daemons=daemons,
                    # The workspace's secret settings, on each daemon's start stdin.
                    daemon_stdin=daemon_stdin,
                    # ... and the ordinary ones, as each daemon's start environment.
                    daemon_env=daemon_env,
                )
            )
        except SandboxImageMissingClientError as exc:
            await builds.mark_hash_image_missing(
                definition.environment_id, definition.image_hash, runner_id
            )
            logger.warning(
                "environment %s: its image %s was gone from the Docker host; rebuilding",
                definition.environment_id,
                definition.image_hash[:12],
            )
            if attempt == 1:
                raise EnvironmentUnavailableError(f"The sandbox could not start: {exc}") from exc
            continue
        except SandboxRunnerError as exc:
            raise EnvironmentUnavailableError(f"The sandbox could not start: {exc}") from exc
        return client, sandbox, image
    raise AssertionError("unreachable")


# --- test runs ---------------------------------------------------------------

# Whether a tool's program can be exec'd: a path containing "/" must be an
# executable regular file; a bare name must be one in a $PATH directory.
# Not `command -v`: dash reports a builtin by its bare name even when a real
# binary exists (`printf`, `echo`, `true`, `test`, `[`, `pwd`), and it passes
# a non-executable file given by path. A tool runs without a shell, so a
# builtin or keyword with no binary (`cd`, `if`, `export`) correctly fails.
# The program is "$1", never interpolated into the script.
_PROGRAM_CHECK = (
    'case "$1" in */*) [ -f "$1" ] && [ -x "$1" ] && { echo "$1"; exit 0; }; exit 1;; esac; '
    'IFS=:; for d in $PATH; do [ -f "$d/$1" ] && [ -x "$d/$1" ] && '
    '{ echo "$d/$1"; exit 0; }; done; exit 1'
)


async def _check_tools(
    client: SandboxRunnerClient, sandbox_id: str, claimed: tests.ClaimedTest
) -> list[EnvironmentTestCheck]:
    checks = []
    for tool in claimed.tools:
        try:
            result = await client.exec(
                sandbox_id,
                ["/bin/sh", "-c", _PROGRAM_CHECK, "sh", tool.program],
                ENVIRONMENT_TEST_CHECK_TIMEOUT_SECONDS,
            )
        except SandboxRunnerError as exc:
            checks.append(
                EnvironmentTestCheck(check="tool", name=tool.name, ok=False, detail=str(exc))
            )
            continue
        ok = result.outcome == "completed" and result.exit_code == 0
        if ok:
            detail = _clip(result.stdout)
        elif result.outcome == "completed":
            detail = (
                f"{tool.program}: no executable file by that name in the image "
                "(a tool runs without a shell, so a shell builtin or keyword cannot run)"
            )
        else:
            detail = f"{tool.program}: the check was stopped ({result.outcome})"
        checks.append(EnvironmentTestCheck(check="tool", name=tool.name, ok=ok, detail=detail))
    return checks


async def _check_builtins(
    client: SandboxRunnerClient, sandbox_id: str, claimed: tests.ClaimedTest
) -> list[EnvironmentTestCheck]:
    checks = []
    if claimed.exec_tool_enabled:
        try:
            result = await client.exec(
                sandbox_id, ["/bin/sh", "-c", "true"], ENVIRONMENT_TEST_CHECK_TIMEOUT_SECONDS
            )
            ok = result.outcome == "completed" and result.exit_code == 0
            detail = "" if ok else _clip(result.stderr) or f"{result.outcome} ({result.exit_code})"
        except SandboxRunnerError as exc:
            ok, detail = False, str(exc)
        checks.append(EnvironmentTestCheck(check="exec", name="exec", ok=ok, detail=detail))
    token = f"collhive test run {claimed.id}\n".encode()
    try:
        await client.write_file(sandbox_id, ENVIRONMENT_TEST_SMOKE_FILE, token)
        read = await client.read_file(sandbox_id, ENVIRONMENT_TEST_SMOKE_FILE)
        ok = read == token
        detail = "" if ok else "read_file returned other bytes than write_file wrote"
    except SandboxRunnerError as exc:
        ok, detail = False, str(exc)
    checks.append(
        EnvironmentTestCheck(check="files", name="write_file/read_file", ok=ok, detail=detail)
    )
    return checks


async def _in_sandbox(
    client: SandboxRunnerClient, sandbox_id: str, claimed: tests.ClaimedTest
) -> list[EnvironmentTestCheck]:
    """Run the checks in the started sandbox, and ALWAYS delete it."""
    try:
        checks = [EnvironmentTestCheck(check="sandbox", name="sandbox", ok=True)]
        checks += await _check_tools(client, sandbox_id, claimed)
        checks += await _check_builtins(client, sandbox_id, claimed)
        return checks
    finally:
        try:
            await client.remove_sandbox(sandbox_id)
        except Exception:  # noqa: BLE001 - the runner's lease sweep is the backstop
            logger.warning(
                "could not delete test sandbox %s; the runner's lease sweep removes it",
                sandbox_id[:12],
                exc_info=True,
            )


async def run_test(
    claimed: tests.ClaimedTest, client_factory: ClientFactory = default_client_factory
) -> bool:
    """Run one claimed test and record it. True when it passed. Never raises
    for a runner, build or check failure: the run records it. Cancelled (the
    worker stopping), it records itself failed — shielded — and re-raises."""
    checks: list[EnvironmentTestCheck] = []
    error: str | None = None
    build_id = None
    try:
        async with heartbeat(tests.heartbeat_test, claimed.id):
            try:
                # The size a session would start with: the test proves the
                # environment can start the way it will be used, or says which runner is too small.
                test_size, too_small = await sessions.start_size(
                    claimed.environment_id, claimed.runner_id
                )
                if too_small is not None:
                    raise EnvironmentUnavailableError(f"{too_small} {RAISE_MAXIMUM_ADVICE}")
                test_gpu, gpu_refused = await sessions.start_gpu(
                    claimed.environment_id, claimed.runner_id
                )
                if gpu_refused is not None:
                    raise EnvironmentUnavailableError(gpu_refused)
                client, sandbox, image = await start_sandbox(
                    claimed,
                    runner_id=claimed.runner_id,
                    size=test_size,
                    gpu=test_gpu,
                    session_id=sessions.sandbox_label(
                        await sessions.install_id(), f"test-{claimed.id}"
                    ),
                    idle_ttl=ENVIRONMENT_TEST_SANDBOX_IDLE_TTL_SECONDS,
                    max_lifetime=ENVIRONMENT_TEST_SANDBOX_MAX_LIFETIME_SECONDS,
                    internet_access=claimed.internet_access,
                    egress=egress_request(claimed.network_allowlist)
                    if claimed.internet_access
                    else None,
                    client_factory=client_factory,
                )
                build_id = image.build_id
                checks.append(EnvironmentTestCheck(check="build", name="image", ok=True))
                checks += await _in_sandbox(client, sandbox.sandbox_id, claimed)
            except (EnvironmentUnavailableError, SandboxRunnerError) as exc:
                error = str(exc)
    except asyncio.CancelledError:
        await asyncio.shield(
            tests.finish_test(claimed.id, checks=checks, error=STOPPED_ERROR, build_id=build_id)
        )
        raise
    except Exception:
        logger.exception("test run %s failed unexpectedly", claimed.id)
        error = UNEXPECTED_ERROR
    failed = [c for c in checks if not c.ok]
    if error is None and failed:
        error = f"{len(failed)} of {len(checks)} checks failed: " + ", ".join(
            c.name for c in failed
        )
    recorded = await tests.finish_test(claimed.id, checks=checks, error=error, build_id=build_id)
    if not recorded:
        logger.warning("test run %s finished after the stale rule failed it", claimed.id)
        return False
    logger.info(
        "test run %s of environment %s %s",
        claimed.id,
        claimed.environment_id,
        "passed" if error is None else f"failed: {error}",
    )
    return error is None


# --- service tool extraction ------------------------------------

# Where list mode runs: the venv's python (where the `collhive` module's .pth
# lives), and node with the shim's list script. Absolute, so nothing the
# author's packages put on $PATH can stand in for them.
# (backend.constants.SERVICE_LIST_COMMANDS; the run commands are its siblings.)


def _list_command(runtime: str) -> tuple[str, list[str]]:
    """The sandbox path to write the source to, and the list-mode argv."""
    if runtime == ServiceRuntime.PYTHON:
        path = f"{ENVIRONMENT_WORK_DIR}/{SERVICE_SOURCE_FILE_PYTHON}"
        return path, list(SERVICE_LIST_COMMANDS["python"])
    if runtime == ServiceRuntime.STDIO_MCP:
        # The launch spec as JSON, and CollHive's bridge in list mode.
        return (
            f"{ENVIRONMENT_WORK_DIR}/{SERVICE_LAUNCH_JSON_FILE}",
            list(SERVICE_LIST_COMMANDS["stdio_mcp"]),
        )
    path = f"{ENVIRONMENT_WORK_DIR}/{SERVICE_SOURCE_FILE_NODE}"
    return path, list(SERVICE_LIST_COMMANDS["node"])


def _list_input(runtime: str, source: str) -> bytes:
    """What list mode reads from its file: the code, or (stdio MCP) the launch spec as JSON
    with its templates unrendered."""
    if runtime == ServiceRuntime.STDIO_MCP:
        return launch_json_bytes(source)
    return source.encode()


async def _list_tools(
    client: SandboxRunnerClient, sandbox_id: str, claimed: revisions.ClaimedRevision
) -> ListedService:
    """Write the source into the started sandbox, run list mode and return
    the validated tools and hooks, and ALWAYS delete the sandbox. ``ToolExtractionError``
    (one line) for anything wrong with the service or the listing."""
    try:
        path, argv = _list_command(claimed.runtime)
        try:
            await client.write_file(sandbox_id, path, _list_input(claimed.runtime, claimed.source))
            await write_helper_files(client, sandbox_id, claimed.helper_files)
            result = await client.exec(sandbox_id, argv, SERVICE_TOOL_EXTRACT_TIMEOUT_SECONDS)
        except SandboxRunnerError as exc:
            raise ToolExtractionError(f"The sandbox could not list the tools: {exc}") from exc
        tail = stderr_tail(result.stderr)
        suffix = f" (stderr: {tail})" if tail else ""
        if result.outcome == "timeout":
            raise ToolExtractionError(
                one_line(
                    f"Listing the tools took longer than {SERVICE_TOOL_EXTRACT_TIMEOUT_SECONDS} "
                    f"seconds (the module's top-level code runs while listing){suffix}"
                )
            )
        if result.outcome == "output_limit":
            raise ToolExtractionError(
                one_line(f"Listing the tools wrote more output than the limit allows{suffix}")
            )
        if result.outcome != "completed":
            raise ToolExtractionError(
                one_line(f"The sandbox was destroyed while listing the tools{suffix}")
            )
        return interpret_list(
            runtime=claimed.runtime,
            exit_code=result.exit_code,
            stdout=result.stdout,
            stderr=result.stderr,
        )
    finally:
        try:
            await client.remove_sandbox(sandbox_id)
        except Exception:  # noqa: BLE001 - the runner's lease sweep is the backstop
            logger.warning(
                "could not delete extraction sandbox %s; the runner's lease sweep removes it",
                sandbox_id[:12],
                exc_info=True,
            )


def _check_stream_tools(stream_tools: Sequence[str], tools: Sequence[dict[str, Any]]) -> None:
    """Every name in the version's ``stream.tools`` is one of the tools read from its code: a
    name the code does not have fails the build, so a typo never silently streams nothing."""
    known = {t.get("name") for t in tools}
    missing = [name for name in stream_tools if name not in known]
    if missing:
        raise ToolExtractionError(
            "stream.tools names "
            + ", ".join(repr(name) for name in missing)
            + ", which the code does not define as a tool"
            + (f" (it defines: {', '.join(sorted(str(n) for n in known))})." if known else ".")
        )


async def run_extraction(
    claimed: revisions.ClaimedRevision, client_factory: ClientFactory = default_client_factory
) -> bool:
    """Extract the tools of one claimed revision and record the outcome.
    True when it succeeded. Never raises for a runner, build or service
    failure: the revision records it (its `error` is author-influenced text,
    bounded to one line). Cancelled (the worker stopping), it records itself
    failed - shielded - and re-raises."""
    tools: list[dict] | None = None
    hooks: list[str] = []
    error: str | None = None
    try:
        async with heartbeat(revisions.heartbeat_revision, claimed.id):
            try:
                client, sandbox, _image = await start_sandbox(
                    claimed,
                    runner_id=claimed.runner_id,
                    session_id=sessions.sandbox_label(
                        await sessions.install_id(), f"extract-{claimed.id}"
                    ),
                    idle_ttl=SERVICE_TOOL_EXTRACT_SANDBOX_IDLE_TTL_SECONDS,
                    max_lifetime=SERVICE_TOOL_EXTRACT_SANDBOX_MAX_LIFETIME_SECONDS,
                    # The author's top-level code runs while listing: no network.
                    internet_access=False,
                    client_factory=client_factory,
                    failed_since=claimed.created_at,
                )
                listed = await _list_tools(client, sandbox.sandbox_id, claimed)
                _check_stream_tools(claimed.stream_tools, listed.tools)
                tools, hooks = listed.tools, listed.hooks
            except (EnvironmentUnavailableError, SandboxRunnerError, ToolExtractionError) as exc:
                error = one_line(str(exc))
    except asyncio.CancelledError:
        await asyncio.shield(revisions.finish_revision(claimed.id, tools=None, error=STOPPED_ERROR))
        raise
    except Exception:
        logger.exception("revision %s failed unexpectedly", claimed.id)
        error = UNEXPECTED_ERROR
    recorded = await revisions.finish_revision(claimed.id, tools=tools, error=error, hooks=hooks)
    if not recorded:
        logger.warning("revision %s finished after the stale rule failed it", claimed.id)
        return False
    logger.info(
        "revision %s of service %s %s",
        claimed.id,
        claimed.service_id,
        "succeeded" if error is None else f"failed: {error}",
    )
    return error is None


async def reconcile_revision_queue() -> list[UUID]:
    """Queue the revision each service lacks for its current source and image
    (see `service_revisions.reconcile_revisions`). Returns the revisions
    queued."""
    queued = await revisions.reconcile_revisions()
    if queued:
        logger.warning("queued %d missing service revision(s)", len(queued))
    return queued


# --- keeping image_status truthful -----------------------------------------


async def _protect_fallback_images(client: SandboxRunnerClient) -> None:
    """Keep the runner's unused-image prune off every fallback image of ALL runners' records (the
    build new sessions rely on while the newest build failed or is running;
    the union, because runners may share one Docker daemon). Best
    effort: an older runner without the route, or an unreachable one, is a warning, never a failed
    reconcile."""
    try:
        await client.protect_images(await builds.protected_image_tags())
    except SandboxRunnerError as exc:
        logger.warning("could not tell the runner which images to keep: %s", exc)


async def _each_runner(
    client_factory: ClientFactory,
    runner_ids: list[UUID | None] | None,
    what: str,
    work: Callable[[UUID | None, SandboxRunnerClient], Awaitable[None]],
) -> None:
    """Run *work* once per runner the sweeps visit (every runner row, disabled included, or the
    implicit dev runner; *runner_ids* overrides): one runner failing is logged and does not stop
    the others' sweep; the first failure is raised once every runner was visited."""
    ids = runner_ids if runner_ids is not None else await runners.sweep_runner_ids()
    first_error: Exception | None = None
    for runner_id in ids:
        try:
            await work(runner_id, await _client(client_factory, runner_id))
        except asyncio.CancelledError:
            raise
        except SandboxRunnerNotConfiguredError:
            continue  # no runner: nothing can be running
        except Exception as exc:  # noqa: BLE001 - one runner's failure must not stop the others
            logger.warning("%s failed on runner %s; retrying later", what, runner_id, exc_info=True)
            first_error = first_error or exc
    if first_error is not None:
        raise first_error


async def reconcile_images(
    client_factory: ClientFactory = sweep_client_factory,
    *,
    runner_ids: list[UUID | None] | None = None,
) -> list[UUID]:
    """On every runner, ask which `collhive-env` images exist and mark every ready
    build of that runner whose image is gone (the runner's unused-image
    prune) — so `image_status` never says `ready` for an image that is not there.
    Returns the builds marked."""
    marked: list[UUID] = []

    async def one(runner_id: UUID | None, client: SandboxRunnerClient) -> None:
        listed_after = await builds.database_now()
        present = await client.list_images()
        gone = await builds.reconcile_images(present, listed_after, runner_id)
        await _protect_fallback_images(client)
        if gone:
            logger.warning(
                "%d environment image(s) were gone from the Docker host of runner %s",
                len(gone),
                runner_id,
            )
        marked.extend(gone)

    await _each_runner(client_factory, runner_ids, "image reconcile", one)
    return marked


# --- execution-environment sessions --------------------------------------------


@dataclass
class SessionReconcile:
    """What one ``reconcile_sessions`` pass did (for the log and the tests)."""

    stale_starts: list[UUID] = field(default_factory=list)
    finished_runs: list[UUID] = field(default_factory=list)
    missing: list[UUID] = field(default_factory=list)
    orphans_deleted: list[str] = field(default_factory=list)


def _session_uuid(label: str, install_hex: str) -> UUID | None:
    """The session id a sandbox's ``session_id`` label names when the
    sandbox is THIS installation's session sandbox; None for anything else —
    another install's sandbox on a shared daemon, a test run's
    (``<install>.test-<id>``) or an unlabelled one, all left to the
    runner's lease sweep."""
    parsed = sessions.parse_sandbox_label(label)
    if parsed is None or parsed[0] != install_hex:
        return None
    try:
        return UUID(parsed[1])
    except ValueError:
        return None


async def _end_and_remove(
    rows: list[sessions.SessionRow],
    reason: EnvironmentSessionEndReason,
    client: SandboxRunnerClient | None,
) -> list[UUID]:
    ended: list[UUID] = []
    for row in rows:
        if await sessions.end_session(row.id, reason, sandbox_id=row.sandbox_id) is None:
            continue
        sessions.trace_session_ended(row.id, row.environment_id, reason)
        ended.append(row.id)
        if client is not None and row.sandbox_id:
            try:
                await client.remove_sandbox(row.sandbox_id)
            except SandboxRunnerError as exc:
                logger.warning("could not delete sandbox %s: %s", row.sandbox_id[:12], exc)
    return ended


async def reconcile_sessions(
    client_factory: ClientFactory = sweep_client_factory,
    *,
    runner_ids: list[UUID | None] | None = None,
) -> SessionReconcile:
    """Keep ``environment_sessions`` and the runners' sandboxes in step, both
    ways, on every runner (each session is judged by the runner
    recorded in its row, a disabled runner included). Every database step is its own committed
    call; no transaction is held while a runner answers.

    1. A session still ``starting`` past ``ENVIRONMENT_SESSION_STARTING_STALE_SECONDS``
       (its process died mid-start) ends ``start_failed``.
    2. A live session of an automation run that is no longer running ends
       ``run_finished`` (the run crashed, or the stale-run reaper closed it),
       and its sandbox is deleted.
    3. A ``running`` session whose sandbox its runner no longer lists ends
       ``idle`` / ``lifetime`` (by its own timestamps) or ``gone``. The rows
       are read BEFORE the listing, so a session started meanwhile — whose
       sandbox the listing may predate — is never judged by it.
    4. A sandbox labelled with THIS installation's id and a session id that
       is not a live session (its conversation deleted, its row ended) is
       deleted. Test-run sandboxes, another install's sandboxes on a shared
       daemon and unlabelled ones are left alone (the runner's lease sweep
       removes them).
    """
    report = SessionReconcile()
    stale = await sessions.stale_starting_sessions(ENVIRONMENT_SESSION_STARTING_STALE_SECONDS)
    report.stale_starts = await _end_and_remove(
        stale, EnvironmentSessionEndReason.START_FAILED, None
    )
    install_hex = (await sessions.install_id()).hex

    async def one(runner_id: UUID | None, client: SandboxRunnerClient) -> None:
        report.finished_runs += await _end_and_remove(
            await sessions.finished_run_sessions(runner_id),
            EnvironmentSessionEndReason.RUN_FINISHED,
            client,
        )
        snapshot = await sessions.running_sessions(runner_id)
        listed = await client.list_sandboxes()
        present = {s.sandbox_id for s in listed}
        now = await sessions.database_now()
        timeouts = await sessions.environment_timeouts({row.environment_id for row in snapshot})
        for row in snapshot:
            if row.sandbox_id in present:
                continue
            idle, lifetime = timeouts.get(row.environment_id, (0, 0))
            reason = (
                sessions.missing_sandbox_reason(
                    row, idle_timeout_seconds=idle, max_lifetime_seconds=lifetime, now=now
                )
                if row.environment_id in timeouts
                else EnvironmentSessionEndReason.GONE
            )
            report.missing += await _end_and_remove([row], reason, None)

        labelled = {s.sandbox_id: _session_uuid(s.session_id, install_hex) for s in listed}
        live = await sessions.live_session_ids(sid for sid in labelled.values() if sid is not None)
        for sandbox_id, session_id in labelled.items():
            if session_id is None or session_id in live:
                continue
            try:
                await client.remove_sandbox(sandbox_id)
            except SandboxRunnerError as exc:
                logger.warning("could not delete orphan sandbox %s: %s", sandbox_id[:12], exc)
                continue
            report.orphans_deleted.append(sandbox_id)

    await _each_runner(client_factory, runner_ids, "session reconcile", one)
    if report.stale_starts or report.finished_runs or report.missing or report.orphans_deleted:
        logger.info(
            "session reconcile: %d stale start(s), %d finished run(s), %d missing sandbox(es) "
            "ended; %d orphan sandbox(es) deleted",
            len(report.stale_starts),
            len(report.finished_runs),
            len(report.missing),
            len(report.orphans_deleted),
        )
    return report


@dataclass
class ContainerReconcile:
    """What one ``reconcile_service_containers`` pass did."""

    stale_starts: list[UUID] = field(default_factory=list)
    missing: list[UUID] = field(default_factory=list)
    released: list[UUID] = field(default_factory=list)
    orphans_deleted: list[str] = field(default_factory=list)


def _container_uuid(label: str, install_hex: str) -> UUID | None:
    """The container id a sandbox's ``session_id`` label names when the
    sandbox is THIS installation's service container (``<install>.svc-<id>``);
    None for anything else."""
    parsed = sessions.parse_sandbox_label(label)
    if parsed is None or parsed[0] != install_hex:
        return None
    if not parsed[1].startswith(SERVICE_CONTAINER_LABEL_PREFIX):
        return None
    try:
        return UUID(parsed[1][len(SERVICE_CONTAINER_LABEL_PREFIX) :])
    except ValueError:
        return None


async def reconcile_service_containers(
    client_factory: ClientFactory = sweep_client_factory,
    *,
    runner_ids: list[UUID | None] | None = None,
) -> ContainerReconcile:
    """Keep ``service_containers`` and the runners' sandboxes in step, both
    ways, on every runner (each container is judged by the
    runner recorded in its row, a disabled runner included). Every database step is its own
    committed call; no transaction is held while a runner answers.

    1. A container still ``starting`` past ``ENVIRONMENT_SESSION_STARTING_STALE_SECONDS``
       (its process died mid-start) ends ``start_failed``.
    2. A ``running`` container whose sandbox its runner no longer lists ends
       ``idle`` / ``lifetime`` (by its own timestamps and its service's lease)
       or ``gone``. The rows are read BEFORE the listing, so a container
       started meanwhile is never judged by a listing that predates it. The
       runner's lease is the authority: a container is never ended while the
       runner still lists it.
    3. A ``replaced`` row whose sandbox its runner no longer lists is marked
       released: until then it keeps counting toward the global sandbox ceiling.
    4. A sandbox labelled with THIS installation's id and a container id that
       has no row at all (its service deleted), or whose row ended
       ``start_failed`` (no call can be in flight), is deleted. A sandbox of any
       other ended row (replaced, an old revision's) is left to its lease, so a
       call in flight finishes.
    """
    report = ContainerReconcile()
    for row in await containers.stale_starting_containers():
        if await containers.end_container(row.id, ServiceContainerEndReason.START_FAILED):
            report.stale_starts.append(row.id)
    install_hex = (await sessions.install_id()).hex

    async def one(runner_id: UUID | None, client: SandboxRunnerClient) -> None:
        snapshot = await containers.running_containers(runner_id)
        unreleased = await containers.unreleased_replaced_containers(runner_id)
        listed = await client.list_sandboxes()
        present = {s.sandbox_id for s in listed}
        now = await containers.database_now()
        leases = await containers.lease_settings({row.service_id for row in snapshot})
        for row in snapshot:
            if row.sandbox_id in present:
                continue
            idle, lifetime = leases.get(row.service_id, (0, 0))
            reason = (
                containers.missing_sandbox_reason(
                    row, idle_timeout_seconds=idle, max_lifetime_seconds=lifetime, now=now
                )
                if row.service_id in leases
                else ServiceContainerEndReason.GONE
            )
            if await containers.end_container(row.id, reason, sandbox_id=row.sandbox_id):
                report.missing.append(row.id)

        for row in unreleased:
            if row.sandbox_id not in present:
                await containers.mark_released(row.id)
                report.released.append(row.id)

        labelled = {s.sandbox_id: _container_uuid(s.session_id, install_hex) for s in listed}
        keep = await containers.container_ids_to_keep(c for c in labelled.values() if c is not None)
        for sandbox_id, container_id in labelled.items():
            if container_id is None or container_id in keep:
                continue
            try:
                await client.remove_sandbox(sandbox_id)
            except SandboxRunnerError as exc:
                logger.warning(
                    "could not delete orphan service sandbox %s: %s", sandbox_id[:12], exc
                )
                continue
            report.orphans_deleted.append(sandbox_id)

    await _each_runner(client_factory, runner_ids, "service container reconcile", one)
    if report.stale_starts or report.missing or report.orphans_deleted:
        logger.info(
            "service container reconcile: %d stale start(s), %d missing sandbox(es) ended; "
            "%d orphan sandbox(es) deleted",
            len(report.stale_starts),
            len(report.missing),
            len(report.orphans_deleted),
        )
    return report


async def run_once(client_factory: ClientFactory = default_client_factory) -> bool:
    """One pass: the stale rule, then at most one job (a build first, else a
    test run, else a service revision's tool extraction). True when a job
    ran."""
    await fail_stale_jobs()
    claimed = await builds.claim_next_build()
    if claimed is not None:
        await run_build(claimed, client_factory)
        return True
    test = await tests.claim_next_test()
    if test is not None:
        await run_test(test, client_factory)
        return True
    revision = await revisions.claim_next_revision()
    if revision is not None:
        await run_extraction(revision, client_factory)
        return True
    return False


async def run_orchestrator_loop(
    *,
    poll_interval: float = ORCHESTRATOR_POLL_INTERVAL_SECONDS,
    reconcile_interval: float = ORCHESTRATOR_IMAGE_RECONCILE_INTERVAL_SECONDS,
    session_reconcile_interval: float = ENVIRONMENT_SESSION_RECONCILE_INTERVAL_SECONDS,
    revision_reconcile_interval: float = ORCHESTRATOR_REVISION_RECONCILE_INTERVAL_SECONDS,
    client_factory: ClientFactory | None = None,
) -> None:
    """Run jobs until cancelled, reconcile the images every
    *reconcile_interval* seconds, the sessions every *session_reconcile_interval*
    and the service revisions every *revision_reconcile_interval* (all first
    at startup). A failed pass (the
    database or the runner down, the runner not configured) is logged and
    retried; the loop never dies of it."""
    logger.info("orchestrator loop started")
    job_clients = client_factory or default_client_factory
    sweep_clients = client_factory or sweep_client_factory
    loop = asyncio.get_running_loop()
    next_reconcile = loop.time()
    next_session_reconcile = loop.time()
    next_revision_reconcile = loop.time()
    while True:
        if loop.time() >= next_revision_reconcile:
            next_revision_reconcile = loop.time() + revision_reconcile_interval
            try:
                await reconcile_revision_queue()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - retried next interval
                logger.warning("revision reconcile failed; retrying later", exc_info=True)
        if loop.time() >= next_session_reconcile:
            next_session_reconcile = loop.time() + session_reconcile_interval
            try:
                await reconcile_sessions(sweep_clients)
            except asyncio.CancelledError:
                raise
            except SandboxRunnerNotConfiguredError:
                pass  # no runner: nothing can be running
            except Exception:  # noqa: BLE001 - retried next interval
                logger.warning("session reconcile failed; retrying later", exc_info=True)
            try:
                await reconcile_service_containers(sweep_clients)
            except asyncio.CancelledError:
                raise
            except SandboxRunnerNotConfiguredError:
                pass  # no runner: nothing can be running
            except Exception:  # noqa: BLE001 - retried next interval
                logger.warning("service container reconcile failed; retrying later", exc_info=True)
        if loop.time() >= next_reconcile:
            next_reconcile = loop.time() + reconcile_interval
            try:
                await reconcile_images(sweep_clients)
            except asyncio.CancelledError:
                raise
            except SandboxRunnerNotConfiguredError:
                pass  # nothing to reconcile against
            except Exception:  # noqa: BLE001 - retried next interval
                logger.warning("image reconcile failed; retrying later", exc_info=True)
        try:
            worked = await run_once(job_clients)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the loop must keep running
            logger.exception("orchestrator pass failed; retrying in %.0fs", poll_interval)
            worked = False
        if not worked:
            await asyncio.sleep(poll_interval)
