"""Execution-environment tool dispatch.

Called by the access chokepoint (``backend/agents/groups/base.py::
_dispatch_tool_call``) for a tool of an environment, AFTER every access,
profile, budget and repeat-call check passed and the turn's own session has
committed — never handed to the agent as pydantic-ai's ``ctx.workspace``
tools (rule 1c). This module holds no SQL: the database half is
``backend/services/environment_sessions.py``, whose every function commits
and closes before it returns, so **no DB transaction is open while the
sandbox runner works** (the lesson).

**The owner.** A session belongs to the turn's ``turn_session_owner``
(``backend/environments/context.py``): the chat turn's conversation, or the
automation run. With none, every environment tool is refused (a tool
error, never a crash).

**Sessions start on their own** (decision 2026-10-14): the first
call to ANY tool of the environment starts its session; ``session_start``
starts one early and reports the timeouts. Starting reserves the row first
(``environment_sessions.reserve``: both ceilings, atomically), then asks
``backend.orchestrator.start_sandbox`` — the one way to start a sandbox —
without building inline (the orchestrator loop builds a missing image; the
call waits), all bounded by ``ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS``.
A call that meets a racing start (the unique index) waits for the
winner's row, under the same bound. While a start waits, the chat turn is
sent ``environment_status`` frames: ``starting``, then ``ready`` or
``failed``.

**A sandbox gone** (the runner's 410: its lease ended it, idle or past its
lifetime, or it was destroyed) ends the row (``idle`` / ``lifetime`` from
the row's own timestamps, else ``gone``). When it was gone BEFORE the call
(the 410 came from the heartbeat a changing call sends first, or from a
read), the call starts a fresh session and runs once more there, and its
result says the earlier files are gone. When it went away WHILE the command
or write ran, it is never run again: a tool error says it may have partly
run. A command the runner had to destroy the sandbox for
(``sandbox_destroyed``) ends it ``force_stopped``.

**Tools:**
- a declared tool: the arguments are checked against its input schema, then
  ``render_argv`` (a refusal is a ``ModelRetry`` with its sentence), then
  the runner's exec with the tool's timeout;
- ``exec`` (only when enabled): ``/bin/sh -c <command>`` in ``/work``;
- ``read_file`` / ``write_file``: a path under ``/work`` (normalised here;
  the runner re-checks it after following symlinks), size caps;
- ``session_start`` / ``session_end``.

**Files**. Before a call runs, every attachment of the turn that
this session does not hold yet is copied into ``/work/in`` (once per session
and attachment; ``environment_session_files``), and ``import_attachment``
copies any attachment of the owner's conversation by its ``<attachment:N>``
token. An environment tool never receives attachment bytes as an argument:
the tokens are resolved here, after the access check, and every read goes
through the conversation-scoped ``backend.services.environment_files``. After
a call, ``/work/out`` is listed and each new regular file is read, its media
type sniffed from its bytes, moved to ``/work/out/.delivered`` and held in the
turn's ``OutputCollector`` (``backend/environments/context.py``) for the
caller to store with the reply or the run's output — within 10 files, 32 MiB
each and 64 MiB in all; the rest is skipped and the result's ``note`` says so.
All transfers run with no database transaction open (the service calls commit
and close; the chokepoint commits first).

A command's result is ``{exit_code, stdout, stderr, truncated, timed_out}``
(plus ``note`` when there is something the model must know). Every
refusal is a ``ModelRetry`` — the chokepoint records it as the call's error
and the model reads the sentence; the turn goes on.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import posixpath
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from pydantic_ai import ModelRetry

from backend.constants import (
    ENVIRONMENT_DELIVERED_DIR,
    ENVIRONMENT_EXEC_TOOL_TIMEOUT_SECONDS,
    ENVIRONMENT_FILE_MAX_BYTES,
    ENVIRONMENT_FILE_PATH_MAX_CHARS,
    ENVIRONMENT_IN_DIR,
    ENVIRONMENT_OUT_DIR,
    ENVIRONMENT_OUTPUT_MAX_FILES,
    ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES,
    ENVIRONMENT_READ_FILE_MAX_BYTES,
    ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS,
    ENVIRONMENT_SESSION_WAIT_POLL_SECONDS,
    ENVIRONMENT_TOOL_OUTPUT_MAX_CHARS,
    ENVIRONMENT_WORK_DIR,
    ENVIRONMENT_WRITE_FILE_MAX_BYTES,
    SERVICE_DAEMON_ERROR_LOG_TAIL_CHARS,
    SERVICE_DAEMON_READY_TIMEOUT_MAX_SECONDS,
    TOOL_RESULT_HEAD_SHARE,
    WORKSPACE_DAEMONS_RESTARTED_NOTE,
)
from backend.conversations.attachments import AttachmentRef, parse_attachment_token
from backend.db.constants import (
    EnvironmentBuiltinTool,
    EnvironmentSessionEndReason,
    EnvironmentSessionStatus,
    TraceEventType,
)
from backend.environments import definition_settings as settings_rules
from backend.environments import live_view, secret_inputs
from backend.environments.context import (
    DeliveredFile,
    SessionOwner,
    environment_call_session,
    environment_status_cb,
    turn_daemons_restarted,
    turn_output_collector,
    turn_session_owner,
    turn_stop_requested,
)
from backend.environments.files import human_size, sanitize_filename
from backend.environments.helper_sync import HelperSyncError, sync_helpers
from backend.environments.helpers import referenced_helper_names
from backend.environments.manifest import takes_secrets
from backend.environments.network_allowlist import egress_request
from backend.environments.render import ArgvRenderError, render_argv
from backend.environments.sandbox_size import SandboxSize
from backend.environments.sniff import sniff_media_type
from backend.sandbox_runner.client import (
    ExecStop,
    SandboxDaemonNotReadyClientError,
    SandboxGoneClientError,
    SandboxGpuBusyClientError,
    SandboxRunnerClient,
    SandboxRunnerError,
    SandboxRunnerRequestError,
)
from backend.sandbox_runner.schemas import ExecResponse
from backend.services import definition_settings, sandbox_gpus
from backend.services import environment_files as files_service
from backend.services import environment_helpers as helpers_service
from backend.services import environment_sessions as sessions
from backend.services import sandbox_runners as runners
from backend.services.environment_sessions import EnvironmentRuntime, SessionRow
from backend.services.secret_store import redact_secrets
from backend.telemetry.writer import write_trace_event

logger = logging.getLogger(__name__)

TRACE_ACTOR = "environment"

NO_OWNER_MESSAGE = (
    "This environment can only be used inside a conversation or an automation run; "
    "it is not available here. Continue without it."
)

_WORK_PREFIX = ENVIRONMENT_WORK_DIR.rstrip("/") + "/"


# --- the frames and trace rows ------------------------------------------------------------


# What the EMPLOYEE is told when a start fails —
# never the model's tool error, which carries operator detail (runner and
# Docker text, ceilings, configuration names).
EMPLOYEE_CEILING_MESSAGE = (
    "The «{name}» environment is busy right now: too many sandboxes are running. "
    "Try again in a few minutes."
)
EMPLOYEE_FAILED_MESSAGE = (
    "The «{name}» environment couldn't start. If this keeps happening, contact your administrator."
)


class _StartProgress:
    """Whether a ``starting`` frame is out with no closing ``ready`` /
    ``failed`` yet, for the ``_ensure_session`` call that owns it."""

    open = False


_start_progress: contextvars.ContextVar[_StartProgress | None] = contextvars.ContextVar(
    "environment_start_progress", default=None
)


async def _status(
    env: EnvironmentRuntime, state: str, *, busy: bool = False, gpu_busy: str | None = None
) -> None:
    """One ``environment_status`` frame to the chat turn, if there is one.
    A failed send never fails the start. A ``failed`` frame always carries
    the fixed employee copy above (*busy*: the ceiling's), never an error
    text - except *gpu_busy*: CollHive's own "All 2 GPUs on «Render box» are in use;
    try again when a session ends." line, which tells the employee what to do. The frame
    names the environment by display name and by id."""
    progress = _start_progress.get()
    if progress is not None:
        progress.open = state == "starting"
    send = environment_status_cb.get()
    if send is None:
        return
    frame: dict[str, Any] = {
        "type": "environment_status",
        "environment_id": str(env.environment_id),
        "environment": env.display_name,
        "state": state,
    }
    if state == "failed":
        template = EMPLOYEE_CEILING_MESSAGE if busy else EMPLOYEE_FAILED_MESSAGE
        frame["message"] = gpu_busy or template.format(name=env.display_name)
    try:
        await send(frame)
    except Exception:  # noqa: BLE001 - the frame is a courtesy; the call goes on
        logger.warning("could not send an environment_status frame", exc_info=True)


class _Trace:
    """The call's place in its turn's trace: ``audit_event_id`` and the
    shared sequence counter."""

    def __init__(self, audit_event_id: Any, seq_ref: list[int]) -> None:
        self.audit_event_id = audit_event_id
        self.seq_ref = seq_ref

    def write(self, event_type: TraceEventType, payload: dict[str, Any]) -> None:
        write_trace_event(self.audit_event_id, self.seq_ref[0], event_type, TRACE_ACTOR, payload)
        self.seq_ref[0] += 1


def _session_payload(env: EnvironmentRuntime, row: SessionRow, owner: SessionOwner) -> dict:
    return {
        "session_id": str(row.id),
        "environment_id": str(env.environment_id),
        "environment": env.display_name,
        "owner": owner.label(),
        # The GPU the sandbox holds, when it has one.
        **({"gpu_id": row.gpu_id} if row.gpu_id else {}),
    }


# --- starting, reusing and ending a session --------------------------------------------------


def _gone_reason(env: EnvironmentRuntime, row: SessionRow) -> EnvironmentSessionEndReason:
    return sessions.missing_sandbox_reason(
        row,
        idle_timeout_seconds=env.idle_timeout_seconds,
        max_lifetime_seconds=env.max_lifetime_seconds,
        now=datetime.now(UTC),
    )


_ENDED_BECAUSE = {
    EnvironmentSessionEndReason.IDLE: "it was idle too long",
    EnvironmentSessionEndReason.LIFETIME: "it reached its maximum lifetime",
    EnvironmentSessionEndReason.FORCE_STOPPED: "its sandbox had to be destroyed",
    EnvironmentSessionEndReason.GONE: "its sandbox was removed",
}


def _new_session_note(env: EnvironmentRuntime, reason: EnvironmentSessionEndReason | None) -> str:
    if reason is None:
        return (
            f"A new session of the «{env.display_name}» environment was started; files "
            "from any earlier session are gone."
        )
    return (
        f"The earlier session of the «{env.display_name}» environment had ended "
        f"({_ENDED_BECAUSE.get(reason, reason.value)}), so a new one was started: files "
        "from the earlier session are gone."
    )


async def _end(
    env: EnvironmentRuntime,
    row: SessionRow,
    reason: EnvironmentSessionEndReason,
    trace: _Trace,
    *,
    sandbox_id: str | None = None,
) -> bool:
    """End *row* (only while it still names *sandbox_id*, when given) and
    trace it. True when this call ended it."""
    ended = await sessions.end_session(row.id, reason, sandbox_id=sandbox_id)
    if ended is None:
        return False
    sessions.trace_session_ended(
        row.id,
        env.environment_id,
        reason,
        audit_event_id=trace.audit_event_id,
        sequence=trace.seq_ref[0],
        environment=env.display_name,
    )
    trace.seq_ref[0] += 1
    return True


async def _remove_sandbox(client: SandboxRunnerClient, sandbox_id: str) -> None:
    try:
        await client.remove_sandbox(sandbox_id)
    except SandboxRunnerError as exc:
        logger.warning(
            "could not delete sandbox %s (%s); its lease removes it", sandbox_id[:12], exc
        )


def _refusal_for_ceiling(env: EnvironmentRuntime, ceiling: str, limit: int) -> str:
    if ceiling == "environment":
        return (
            f"The «{env.display_name}» environment already has its maximum of {limit} "
            "running session(s) (the environment's instance ceiling, set by an administrator). "
            "No session could be started: tell the user, and try again later."
        )
    return (
        f"The maximum of {limit} running sandboxes across all environments is reached "
        "(the global ceiling, set by an administrator). No session could be started: tell "
        "the user, and try again later."
    )


async def _wait_for_start(
    env: EnvironmentRuntime, row: SessionRow, deadline: float
) -> SessionRow | None:
    """A racing call's start: poll its row until it runs or ends, bounded by
    *deadline* (the loop clock). None when the row is a dead start (older
    than ``ENVIRONMENT_SESSION_STARTING_STALE_SECONDS``): the caller
    reserves again, which ends it and starts afresh."""
    loop = asyncio.get_running_loop()
    current: SessionRow | None = row
    while current is not None and current.status == EnvironmentSessionStatus.STARTING:
        # The database's clock, the one `started_at` was written with (a
        # skewed process clock must not call a live start dead).
        if sessions.is_stale_start(current, await sessions.database_now()):
            return None
        if loop.time() >= deadline:
            message = (
                f"The «{env.display_name}» environment's session did not start within "
                f"{ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS:.0f} seconds."
            )
            await _status(env, "failed")
            raise ModelRetry(message)
        await asyncio.sleep(ENVIRONMENT_SESSION_WAIT_POLL_SECONDS)
        current = await sessions.get_session(row.id)
    if current is None or current.status != EnvironmentSessionStatus.RUNNING:
        message = (
            f"The «{env.display_name}» environment's session could not be started. "
            "Tell the user the environment could not be used."
        )
        await _status(env, "failed")
        raise ModelRetry(message)
    return current


def _row_size(row: SessionRow) -> SandboxSize | None:
    """The size recorded in a session's row; None when the row records none (no runner to judge
    by, or a session from before sizes), which starts the sandbox at today's size."""
    if row.cpus is None or row.memory_mib is None or row.work_mib is None:
        return None
    return SandboxSize(row.cpus, row.memory_mib, row.work_mib)


async def _start(
    env: EnvironmentRuntime, row: SessionRow, owner: SessionOwner, trace: _Trace, deadline: float
) -> SessionRow:
    """Start the reserved *row*'s sandbox through ``start_sandbox``, bounded
    by *deadline*. On any failure the row ends ``start_failed`` (its
    sandbox, if one was made, is deleted) and the call gets a tool error."""
    from backend.orchestrator import EnvironmentUnavailableError, start_sandbox

    loop = asyncio.get_running_loop()
    await _status(env, "starting")
    sandbox_id: str | None = None
    client: SandboxRunnerClient | None = None
    try:
        async with asyncio.timeout(max(deadline - loop.time(), 0)):
            label = sessions.sandbox_label(await sessions.install_id(), str(row.id))
            # The runner recorded in the session's row: where its sandbox and its
            # image are, for as long as the session lives.
            client, info, _image = await start_sandbox(
                env,
                runner_id=row.runner_id,
                session_id=label,
                idle_ttl=env.idle_timeout_seconds,
                max_lifetime=env.max_lifetime_seconds,
                internet_access=env.internet_access,
                # Only these sites, when the environment lists some; else no `egress` field
                # (the whole public web, as always).
                egress=egress_request(env.network_allowlist) if env.internet_access else None,
                build_inline=False,
                # The size recorded in the session's row when it was reserved.
                size=_row_size(row),
                # The GPU the environment asks for.
                gpu=env.gpu,
            )
        sandbox_id = info.sandbox_id
    except asyncio.CancelledError:
        # The turn was cancelled: never leave the reservation counting
        # against the ceilings. (A sandbox the runner made meanwhile has no
        # live row: the reconcile deletes it.)
        await asyncio.shield(_end(env, row, EnvironmentSessionEndReason.START_FAILED, trace))
        raise
    except (EnvironmentUnavailableError, SandboxRunnerError, TimeoutError) as exc:
        reason = (
            f"it did not start within {ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS:.0f} seconds."
            if isinstance(exc, TimeoutError)
            else str(exc)
        )
        await _end(env, row, EnvironmentSessionEndReason.START_FAILED, trace)
        message = (
            f"The «{env.display_name}» environment could not be started: {reason} "
            "Tell the user the environment could not be used."
        )
        gpu_busy = None
        if isinstance(exc.__cause__, SandboxGpuBusyClientError):
            # Composed here from the runner's name and report, never the runner's own text.
            gpu_busy = await sandbox_gpus.busy_message(row.runner_id, env.gpu)
            message = (
                f"The «{env.display_name}» environment could not be started: {gpu_busy} "
                "Tell the user the environment could not be used."
            )
        await _status(env, "failed", gpu_busy=gpu_busy)
        raise ModelRetry(message) from exc
    assert client is not None and sandbox_id is not None
    if not await sessions.mark_running(row.id, sandbox_id, info.gpu_id):
        # Ended while starting (its conversation deleted, a reconcile).
        await _remove_sandbox(client, sandbox_id)
        message = f"The «{env.display_name}» environment's session ended while it was starting."
        await _status(env, "failed")
        raise ModelRetry(message)
    started = await sessions.get_session(row.id)
    assert started is not None
    trace.write(TraceEventType.ENVIRONMENT_SESSION_STARTED, _session_payload(env, started, owner))
    await _status(env, "ready")
    return started


async def _ensure_session(
    env: EnvironmentRuntime,
    owner: SessionOwner,
    *,
    user_id: Any,
    trace: _Trace,
    verify: bool = False,
) -> tuple[SessionRow, bool]:
    """The owner's running session of *env*: reused, waited for (a racing
     start), or started now. Returns ``(row, started_here)``. *verify*
     (``session_start``) asks the runner whether a reused sandbox is still
     there, and starts a new one when it is not.

     Every ``starting`` frame ends in ``ready`` or ``failed`` by construction
    a return with one still open sends ``ready``;
     any exception with one open sends ``failed`` (the generic employee copy)
     before it propagates. A cancelled turn sends nothing (decided: the turn
     is ending and the frame would go to a closing connection)."""
    progress = _StartProgress()
    token = _start_progress.set(progress)
    try:
        result = await _ensure_session_steps(
            env, owner, user_id=user_id, trace=trace, verify=verify
        )
        if progress.open:
            await _status(env, "ready")
        environment_call_session.set(result[0].id)
        return result
    except asyncio.CancelledError:
        raise
    except BaseException:
        if progress.open:
            await _status(env, "failed")
        raise
    finally:
        _start_progress.reset(token)


async def _ensure_session_steps(
    env: EnvironmentRuntime,
    owner: SessionOwner,
    *,
    user_id: Any,
    trace: _Trace,
    verify: bool,
) -> tuple[SessionRow, bool]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ENVIRONMENT_SESSION_START_TIMEOUT_SECONDS
    for _attempt in range(4):
        reservation = await sessions.reserve(
            env.environment_id, owner, user_id=user_id, definition_hash=env.image_hash
        )
        for dead in reservation.stale_ended:
            sessions.trace_session_ended(
                dead.session_id, dead.environment_id, EnvironmentSessionEndReason.START_FAILED
            )
        if reservation.kind == "gone":
            raise ModelRetry(f"The «{env.display_name}» environment no longer exists.")
        if reservation.kind == "too_small":
            # The runner cannot give the environment's size now: never
            # started smaller than configured. The message names the runner and the numbers.
            await _status(env, "failed")
            raise ModelRetry(
                f"{reservation.message} The «{env.display_name}» environment cannot start until an "
                "administrator gives the runner more room or lowers the environment's size. "
                "Tell the user the environment could not be used."
            )
        if reservation.kind == "gpu_refused":
            # The runner is no longer dedicated to GPU sandboxes, or reports no matching GPU
            #: never started without the GPU it asks for.
            await _status(env, "failed")
            raise ModelRetry(
                f"{reservation.message} The «{env.display_name}» environment cannot start until "
                "an administrator fixes it. Tell the user the environment could not be used."
            )
        if reservation.kind == "refused":
            assert reservation.ceiling is not None and reservation.limit is not None
            trace.write(
                TraceEventType.ENVIRONMENT_SESSION_REFUSED,
                {
                    "environment_id": str(env.environment_id),
                    "environment": env.display_name,
                    "owner": owner.label(),
                    "ceiling": reservation.ceiling,
                    "limit": reservation.limit,
                },
            )
            message = _refusal_for_ceiling(env, reservation.ceiling, reservation.limit)
            await _status(env, "failed", busy=True)
            raise ModelRetry(message)
        row = reservation.row
        assert row is not None
        if reservation.kind == "created":
            return await _start(env, row, owner, trace, deadline), True
        if row.status == EnvironmentSessionStatus.STARTING:
            await _status(env, "starting")
            running = await _wait_for_start(env, row, deadline)
            if running is None:
                continue  # a dead start: reserving again ends it
            return running, False  # `ready` is sent by `_ensure_session`
        if not verify:
            return row, False
        assert row.sandbox_id is not None
        try:
            client = await runners.client_for_recorded(row.runner_id, allow_disabled=False)
            await client.heartbeat(row.sandbox_id)
        except SandboxGoneClientError:
            await _end(env, row, _gone_reason(env, row), trace, sandbox_id=row.sandbox_id)
            continue
        except SandboxRunnerError as exc:
            raise ModelRetry(_runner_failed(env, exc)) from exc
        return row, False
    raise ModelRetry(f"The «{env.display_name}» environment's session could not be started.")


def _runner_failed(env: EnvironmentRuntime, exc: SandboxRunnerError) -> str:
    return (
        f"The «{env.display_name}» environment could not run this call: {exc} "
        "Tell the user if it keeps failing."
    )


# --- the arguments ------------------------------------------------------------------------


def _check_arguments(schema: dict[str, Any], args: dict[str, Any]) -> None:
    """The value constraints the input schema states (``render_argv`` checks
    only types): unknown arguments, ``enum``, ``minimum`` / ``maximum`` and
    ``minLength`` / ``maxLength``. Raises ``ModelRetry`` naming the argument.

    ``pattern`` is NOT enforced (decision): JSON Schema
    patterns are ECMA-262, Python's ``re`` differs, and an admin pattern
    run against model text is a ReDoS risk. Nothing here compiles one either;
    the model still sees it in the schema. ``render_argv`` already makes
    each value exactly one argv token, with no shell."""
    properties: dict[str, Any] = schema.get("properties") or {}
    _refuse_unknown(properties, args)
    for name, value in args.items():
        prop = properties[name]
        if value is None or not isinstance(prop, dict):
            continue
        if "enum" in prop and value not in prop["enum"]:
            raise ModelRetry(f"The argument {name!r} must be one of {prop['enum']!r}.")
        if isinstance(value, int | float) and not isinstance(value, bool):
            if "minimum" in prop and value < prop["minimum"]:
                raise ModelRetry(f"The argument {name!r} must be at least {prop['minimum']}.")
            if "maximum" in prop and value > prop["maximum"]:
                raise ModelRetry(f"The argument {name!r} must be at most {prop['maximum']}.")
        if isinstance(value, str):
            if "minLength" in prop and len(value) < prop["minLength"]:
                raise ModelRetry(
                    f"The argument {name!r} must be at least {prop['minLength']} characters."
                )
            if "maxLength" in prop and len(value) > prop["maxLength"]:
                raise ModelRetry(
                    f"The argument {name!r} must be at most {prop['maxLength']} characters."
                )


def _refuse_unknown(properties: dict[str, Any], args: dict[str, Any]) -> None:
    for name in args:
        if name not in properties:
            known = ", ".join(sorted(properties)) or "none"
            raise ModelRetry(f"Unknown argument {name!r}; this tool takes: {known}.")


def _string_arg(args: dict[str, Any], name: str) -> str:
    value = args.get(name)
    if not isinstance(value, str):
        raise ModelRetry(f"The argument {name!r} must be a string.")
    return value


def confine_path(path: Any) -> str:
    """*path* (relative to ``/work``, or absolute inside it) as a normalised
    absolute path under ``/work`` — or ``ModelRetry``. Lexical only (``..``,
    an absolute path elsewhere); the runner re-checks it after following
    symlinks, so a link out of ``/work`` is refused there."""
    if not isinstance(path, str) or not path.strip():
        raise ModelRetry("A file path is required (relative to /work, e.g. 'out/result.txt').")
    if "\x00" in path or len(path) > ENVIRONMENT_FILE_PATH_MAX_CHARS:
        raise ModelRetry(
            f"That path is not usable (no NUL, at most {ENVIRONMENT_FILE_PATH_MAX_CHARS} "
            "characters)."
        )
    joined = path if path.startswith("/") else posixpath.join(ENVIRONMENT_WORK_DIR, path)
    normalised = posixpath.normpath(joined)
    if not normalised.startswith(_WORK_PREFIX):
        raise ModelRetry(
            f"The path {path!r} is outside {ENVIRONMENT_WORK_DIR}; only files under "
            f"{ENVIRONMENT_WORK_DIR} can be read or written."
        )
    return normalised


# --- running one call -------------------------------------------------------------------------


#: The call's text scrub (every secret value the turn holds, ``SecretSwap.scrub_text``): applied to
#: what the sandbox returned BEFORE it is clipped, so a cut can never leave half a value behind.
_scrub_text: contextvars.ContextVar[Callable[[str], str] | None] = contextvars.ContextVar(
    "environment_scrub_text", default=None
)


def _scrubbed(text: str) -> str:
    scrub = _scrub_text.get()
    return scrub(text) if scrub is not None else text


def _with_setting_secrets(
    scrub: Callable[[str], str] | None, secrets: dict[str, str]
) -> Callable[[str], str] | None:
    """The call's text scrub with the workspace's secret setting values added: each one (4 or
    more characters) shown as ``[secret NAME]`` wherever it comes back (command output, a file,
    an error). The turn's own scrub runs first."""
    if not secrets:
        return scrub

    def scrubbed(text: str) -> str:
        text = scrub(text) if scrub is not None else text
        return redact_secrets(text, secrets)

    return scrubbed


def _clip(text: str) -> tuple[str, bool]:
    """Bound one output stream to ``ENVIRONMENT_TOOL_OUTPUT_MAX_CHARS`` (the
    trace's capture): its start and its end around a marker
    naming the cut — a command's failure is usually at the end — in the same
    2/3 + 1/3 shape as the model-facing cap that follows (that cap and
    ``read_more`` work on this capture)."""
    # NUL is replaced: the result is stored as JSON in the trace and Postgres
    # JSONB refuses \u0000 (a command may print binary).
    text = text.replace("\x00", "\ufffd")
    cap = ENVIRONMENT_TOOL_OUTPUT_MAX_CHARS
    if len(text) <= cap:
        return text, False
    # The marker is sized with the longest digits it can have.
    keep = cap - len(_CLIP_MARKER.format(kb=len(text) / 1024))
    head_num, head_den = TOOL_RESULT_HEAD_SHARE
    head = keep * head_num // head_den
    tail = keep - head
    cut = len(text) - head - tail
    return text[:head] + _CLIP_MARKER.format(kb=cut / 1024) + text[len(text) - tail :], True


_CLIP_MARKER = "\n…[{kb:.1f} KB cut from the middle of the output]…\n"


_FORCE_STOP_NOTE = (
    "The command was stopped ({why}). Stopping it stopped every process your commands "
    "started in the sandbox (including background processes); restart what you need."
)


def _exec_result(response: ExecResponse) -> dict[str, Any]:
    stdout, cut_out = _clip(_scrubbed(response.stdout))
    stderr, cut_err = _clip(_scrubbed(response.stderr))
    result: dict[str, Any] = {
        "exit_code": response.exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": cut_out or cut_err or response.outcome == "output_limit",
        "timed_out": response.outcome == "timeout",
    }
    if response.outcome == "timeout":
        result["note"] = _FORCE_STOP_NOTE.format(why="it ran past its timeout")
    elif response.outcome == "output_limit":
        result["note"] = _FORCE_STOP_NOTE.format(why="it wrote more output than allowed")
    if response.daemons_restarted:
        # The workspace's background processes lost their state since the last call: said first,
        # so the model sees it before anything else in the result.
        names = ", ".join(f"«{n}»" for n in response.daemons_restarted)
        restarted = WORKSPACE_DAEMONS_RESTARTED_NOTE.format(names=names)
        return {
            "note": "\n".join(filter(None, [restarted, result.get("note")])),
            **{k: v for k, v in result.items() if k != "note"},
        }
    return result


def _request_refusal(env: EnvironmentRuntime, exc: SandboxRunnerRequestError, path: str) -> str:
    if isinstance(exc, SandboxDaemonNotReadyClientError):
        # Nothing ran. The model is told which background process, why, and how it ended.
        tail = exc.log_tail.strip()[-SERVICE_DAEMON_ERROR_LOG_TAIL_CHARS:]
        return (
            f"The «{exc.daemon}» background process of the «{env.display_name}» workspace is not "
            f"ready ({exc.state}): {exc.detail}" + (f"\nIts last output:\n{tail}" if tail else "")
        )
    if exc.status_code == 404:
        return f"No such file: {path!r}."
    if exc.status_code == 413:
        return f"The file {path!r} is too large."
    return f"The «{env.display_name}» environment refused the call: {exc.detail}"


class _LostMidCommand(Exception):
    """The sandbox went away after the call had reached it:
    the command may have partly run, so it is never run again."""


LOST_MID_COMMAND_MESSAGE = (
    "The sandbox was lost while the command ran; it may have partly run. "
    "The next call starts a new, empty session."
)


async def _run(
    env: EnvironmentRuntime,
    tool: str,
    args: dict[str, Any],
    row: SessionRow,
    live: live_view.LiveCall | None = None,
    secret_stdin: bytes | None = None,
    settings_env: dict[str, str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Run one call in the sandbox. Returns ``(result, destroyed)`` —
    *destroyed* when the runner had to destroy the sandbox. Raises
    ``SandboxGoneClientError`` when the sandbox was already gone (the caller
    restarts and runs the call there), ``_LostMidCommand`` when it went
    away while a command or a write was under way (never re-run), or
    ``ModelRetry``.

    A call that changes anything (``exec``, a declared tool, ``write_file``)
    first renews the lease (a heartbeat): a 410 there means the sandbox was
    gone before the call, so running it in a fresh session is safe; a 410
    from the call itself means it may have partly run. ``read_file`` changes
    nothing, so it is simply run again."""
    assert row.sandbox_id is not None
    sandbox_id = row.sandbox_id
    # The runner the session is recorded on, never the environment's current choice.
    client = await runners.client_for_recorded(row.runner_id, allow_disabled=False)
    if tool != EnvironmentBuiltinTool.READ_FILE:
        await client.heartbeat(sandbox_id)  # a 410 here: gone before the call
        has_daemons = await _has_daemons(row)
        wanted = turn_stop_requested.get()
        # Only a command of a chat turn in a sandbox with daemons can be stopped on purpose.
        stop = ExecStop(wanted=wanted) if has_daemons and wanted is not None else None
        try:
            return await _run_call(
                client,
                env,
                tool,
                args,
                sandbox_id,
                live,
                row.runner_id,
                stop=stop,
                daemons=has_daemons,
                secret_stdin=secret_stdin,
                settings_env=settings_env,
            )
        except SandboxGoneClientError as exc:
            raise _LostMidCommand(str(exc)) from exc
        except asyncio.CancelledError:
            # The employee's Stop was told to the runner (see `ExecStop`), which restarts
            # the sandbox's background processes and says so: only then does the turn's
            # closing line (the bubble's quiet note) claim it.
            if stop is not None and stop.daemons_restarted:
                cell = turn_daemons_restarted.get()
                if cell is not None:
                    cell[0] = True
            raise
    return await _run_call(client, env, tool, args, sandbox_id)


async def _has_daemons(row: SessionRow) -> bool:
    """Whether the session's sandbox was started with daemons (its image's)."""
    try:
        return await sessions.session_has_daemons(row.environment_id, row.definition_hash)
    except Exception:  # noqa: BLE001 - never costs the call
        logger.warning("could not tell whether the call's sandbox has daemons", exc_info=True)
        return False


async def _run_call(
    client: SandboxRunnerClient,
    env: EnvironmentRuntime,
    tool: str,
    args: dict[str, Any],
    sandbox_id: str,
    live: live_view.LiveCall | None = None,
    runner_id: Any = None,
    *,
    stop: ExecStop | None = None,
    daemons: bool = False,
    secret_stdin: bytes | None = None,
    settings_env: dict[str, str] | None = None,
) -> tuple[dict[str, Any], bool]:
    if tool == EnvironmentBuiltinTool.READ_FILE:
        path = confine_path(args.get("path"))
        try:
            data = await client.read_file(sandbox_id, path)
        except SandboxRunnerRequestError as exc:
            raise ModelRetry(_request_refusal(env, exc, path)) from exc
        truncated = len(data) > ENVIRONMENT_READ_FILE_MAX_BYTES
        shown = data[:ENVIRONMENT_READ_FILE_MAX_BYTES]
        if _scrub_text.get() is not None:
            # Scrubbed before the cut, on the whole file: a cut never leaves half a value.
            shown = _scrubbed(data.decode("utf-8", errors="replace")).encode()[
                :ENVIRONMENT_READ_FILE_MAX_BYTES
            ]
        result: dict[str, Any] = {
            "path": path,
            # NUL is replaced too: the result is stored as JSON in the trace,
            # and Postgres JSONB refuses \u0000 (a binary file read as text,
            # e.g. an attachment in /work/in, would lose its trace row).
            "content": shown.decode("utf-8", errors="replace").replace("\x00", "\ufffd"),
            "size_bytes": len(data),
            "truncated": truncated,
        }
        return result, False
    if tool == EnvironmentBuiltinTool.WRITE_FILE:
        path = confine_path(args.get("path"))
        data = _string_arg(args, "content").encode("utf-8")
        if len(data) > ENVIRONMENT_WRITE_FILE_MAX_BYTES:
            raise ModelRetry(
                f"The content is {len(data)} bytes; write_file takes at most "
                f"{ENVIRONMENT_WRITE_FILE_MAX_BYTES} bytes."
            )
        try:
            await client.write_file(sandbox_id, path, data)
        except SandboxRunnerRequestError as exc:
            raise ModelRetry(_request_refusal(env, exc, path)) from exc
        return {"path": path, "bytes_written": len(data)}, False
    if tool == EnvironmentBuiltinTool.EXEC:
        argv = ["/bin/sh", "-c", _string_arg(args, "command")]
        timeout = ENVIRONMENT_EXEC_TOOL_TIMEOUT_SECONDS
    else:
        spec = env.tools[tool]
        try:
            argv = render_argv(spec.argv_template, spec.input_schema, args)
        except ArgvRenderError as exc:
            raise ModelRetry(str(exc)) from exc
        timeout = float(spec.timeout_seconds)
    # Only a DECLARED tool with its live view on streams: the exec tool (and so a helper run
    # through it) never carries a spec, so it never gets a channel.
    spec = live.spec if live is not None and tool != EnvironmentBuiltinTool.EXEC else None
    # What only a sandbox with daemons needs, so any other call is the request it always was.
    daemon_options: dict[str, Any] = {}
    if stop is not None:
        daemon_options["stop"] = stop
    if daemons:
        daemon_options["daemons"] = True
    if secret_stdin and tool != EnvironmentBuiltinTool.EXEC:
        # Only a declared tool's command gets its secret inputs, on its stdin.
        daemon_options["stdin"] = secret_stdin
    if settings_env:
        # The workspace's ordinary settings, for this one command (the file tools run no command).
        daemon_options["env"] = settings_env
    try:
        if spec is not None:
            await live_view.announce(
                spec=spec,
                tool=tool,
                server_id=env.environment_id,
                server_kind="environment",
                user_id=live.user_id,  # type: ignore[union-attr]
                runner_id=runner_id,
                sandbox_id=sandbox_id,
                timeout_seconds=timeout,
                # The command may first wait for the workspace's daemons (outside its time).
                daemon_wait_seconds=SERVICE_DAEMON_READY_TIMEOUT_MAX_SECONDS if daemons else 0.0,
            )
            response = await client.exec(
                sandbox_id, argv, timeout, stream=spec, declared=True, **daemon_options
            )
            live.summary = response.stream  # type: ignore[union-attr]
        else:
            response = await client.exec(
                sandbox_id,
                argv,
                timeout,
                declared=tool != EnvironmentBuiltinTool.EXEC,
                **daemon_options,
            )
    except SandboxRunnerRequestError as exc:
        raise ModelRetry(_request_refusal(env, exc, "")) from exc
    return _exec_result(response), response.outcome == "sandbox_destroyed"


# --- files in and out of the sandbox --------------------------------------------------

_IN_PREFIX = ENVIRONMENT_IN_DIR.rstrip("/") + "/"

#: Moves a file out of /work/out into its own per-delivery directory ($1 the
#: file, $2 the delivered directory, $3 the name, $4 the delivery id) BEFORE it
#: is read: the copy read is the moved one, so a file that grows between the
#: listing and the read cannot be half-delivered, and a file that cannot be
#: moved is never delivered (and so never delivered again).
_MOVE_SCRIPT = (
    # A stray non-directory called .delivered (a file or a link the model made)
    # is removed first, or no later delivery could ever move: it is not a
    # deliverable. $4 is a fresh directory name per delivery.
    '[ -d "$2" ] || rm -f -- "$2"; mkdir -p -- "$2/$4" && mv -- "$1" "$2/$4/$3"'
)
_MOVE_TIMEOUT_SECONDS = 30.0
_DELIVERED_NAME = posixpath.basename(ENVIRONMENT_DELIVERED_DIR)
_TOTAL_LABEL = human_size(ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES)


def _import_destination(path: Any) -> str:
    """The destination *path* of ``import_attachment`` as an absolute path
    under ``/work/in``: relative to it, or absolute inside it; normalised,
    no ``..`` out of it. ``ModelRetry`` otherwise."""
    if not isinstance(path, str) or not path.strip():
        raise ModelRetry("The argument 'path' must be a non-empty string when given.")
    if "\x00" in path or len(path) > ENVIRONMENT_FILE_PATH_MAX_CHARS:
        raise ModelRetry(
            f"That path is not usable (no NUL, at most {ENVIRONMENT_FILE_PATH_MAX_CHARS} "
            "characters)."
        )
    joined = path if path.startswith("/") else posixpath.join(ENVIRONMENT_IN_DIR, path)
    normalised = posixpath.normpath(joined)
    if not normalised.startswith(_IN_PREFIX):
        raise ModelRetry(
            f"The path {path!r} is not under {ENVIRONMENT_IN_DIR}; import_attachment only "
            f"writes below {ENVIRONMENT_IN_DIR}."
        )
    return normalised


def _refuse_attachment_tokens(tool: str, args: dict[str, Any]) -> None:
    """An ``<attachment:N>`` token means nothing to a sandbox tool but
    ``import_attachment``: the bytes are never substituted into a command.
    The attachments of this turn are already in /work/in."""
    for name, value in args.items():
        if parse_attachment_token(value) is not None:
            raise ModelRetry(
                f"The argument {name!r} is an attachment token, which only import_attachment "
                f"takes. Files attached to this message are already in {ENVIRONMENT_IN_DIR}; "
                "to use an earlier attachment, call import_attachment with its token first."
            )


def _copied_trace(
    trace: _Trace, session_id: Any, name: str, size: int, media_type: str, source: str
) -> None:
    trace.write(
        TraceEventType.ENVIRONMENT_FILE_IN,
        {
            "session_id": str(session_id),
            "name": name,
            "size": size,
            "media_type": media_type,
            "source": source,
        },
    )


async def _copy_attachment(
    row: SessionRow,
    owner: SessionOwner,
    user_id: Any,
    trace: _Trace,
    *,
    attachment_id: Any,
    filename: str | None,
    explicit_path: str | None,
    source: str,
) -> tuple[str, int, bool]:
    """Copy one conversation attachment into the session's /work/in. Returns
    ``(path, size, newly_copied)``; ``newly_copied`` is False when the
    attachment was already there (idempotent per session and attachment; an
    explicit path always writes). The attachment is read only if it is an
    attachment of THIS owner's conversation (``ModelRetry`` otherwise), and
    no transaction is open during the runner transfer.
    ``SandboxGoneClientError`` propagates (the caller restarts the session)."""
    assert row.sandbox_id is not None and owner.conversation_id is not None
    # An explicit path on an attachment this session already holds is one more
    # copy: a failure of it must not drop the record of the first.
    keep_record = explicit_path is not None and attachment_id in (
        await files_service.copied_paths(row.id)
    )
    try:
        path, newly = await files_service.reserve_copy_path(
            row.id, attachment_id, filename, explicit_path=explicit_path
        )
    except ValueError as exc:
        raise ModelRetry(str(exc)) from exc
    if not newly and explicit_path is None:
        return path, 0, False
    stored = await files_service.read_conversation_attachment(
        conversation_id=owner.conversation_id, user_id=user_id, attachment_id=attachment_id
    )
    if stored is None:
        if not keep_record:
            await files_service.forget_copy(row.id, attachment_id)
        raise ModelRetry("That attachment is not available in this conversation.")
    try:
        client = await runners.client_for_recorded(row.runner_id, allow_disabled=False)
        await client.write_file(row.sandbox_id, path, stored.data)
    except SandboxGoneClientError:
        raise
    except asyncio.CancelledError:
        # The turn was cancelled mid-write: the record must not claim a file
        # that never arrived.
        if not keep_record:
            await asyncio.shield(files_service.forget_copy(row.id, attachment_id))
        raise
    except SandboxRunnerError as exc:
        if not keep_record:
            await files_service.forget_copy(row.id, attachment_id)
        if isinstance(exc, SandboxRunnerRequestError):
            raise ModelRetry(f"Could not copy the file to {path}: {exc.detail}") from exc
        raise
    _copied_trace(
        trace, row.id, path.rsplit("/", 1)[-1], len(stored.data), stored.media_type, source
    )
    return path, len(stored.data), True


async def _copy_in_turn(
    row: SessionRow,
    owner: SessionOwner,
    user_id: Any,
    trace: _Trace,
    refs: list[AttachmentRef] | None,
) -> list[str]:
    """Copy every attachment of THIS turn into the session's /work/in, once
    per (session, attachment): the notes naming what arrived (and what could
    not be copied). Nothing for an automation run or a turn without
    attachments. A copy that fails for any reason but a vanished sandbox
    is reported in the notes and tried again on the next call."""
    if owner.conversation_id is None or not refs:
        return []
    notes: list[str] = []
    copied: list[str] = []
    for ref in refs:
        if ref.earlier_turn or ref.attachment_id is None:
            continue
        try:
            path, size, newly = await _copy_attachment(
                row,
                owner,
                user_id,
                trace,
                attachment_id=ref.attachment_id,
                filename=ref.filename,
                explicit_path=None,
                source="turn",
            )
        except SandboxGoneClientError:
            raise
        except (ModelRetry, SandboxRunnerError) as exc:
            notes.append(
                f"Could not copy {ref.filename or 'an attached file'} into "
                f"{ENVIRONMENT_IN_DIR}: {exc}"
            )
            continue
        if newly:
            copied.append(f"{path} ({human_size(size)})")
    if copied:
        notes.insert(0, f"Copied into {ENVIRONMENT_IN_DIR}: {', '.join(copied)}.")
    return notes


def _token_ref(token: str, refs: list[AttachmentRef] | None) -> AttachmentRef:
    index = parse_attachment_token(token)
    if index is None:
        raise ModelRetry(
            "The argument 'attachment' must be exactly an attachment token such as "
            "<attachment:0>, as listed with the message."
        )
    by_index = {ref.index: ref for ref in refs or []}
    ref = by_index.get(index)
    if ref is None or ref.attachment_id is None:
        valid = ", ".join(f"<attachment:{i}>" for i in sorted(by_index))
        raise ModelRetry(
            f"{token!r} is not an attachment of this conversation. "
            + (f"Valid tokens: {valid}." if valid else "There are no attachments to import.")
        )
    return ref


async def _import_attachment(
    row: SessionRow,
    owner: SessionOwner,
    user_id: Any,
    trace: _Trace,
    args: dict[str, Any],
    refs: list[AttachmentRef] | None,
) -> dict[str, Any]:
    """``import_attachment``: copy one of the conversation's attachments into
    /work/in. The token is resolved here, after the access check, against
    the conversation's own attachments; the bytes are read only through
    the conversation-scoped service."""
    ref = _token_ref(_string_arg(args, "attachment"), refs)
    destination = _import_destination(args["path"]) if args.get("path") is not None else None
    path, size, newly = await _copy_attachment(
        row,
        owner,
        user_id,
        trace,
        attachment_id=ref.attachment_id,
        filename=ref.filename,
        explicit_path=destination,
        source="import",
    )
    if not newly:
        return {
            "status": "already_present",
            "path": path,
            "note": f"It was already copied to {path}; pass a path to write it again elsewhere.",
        }
    return {"status": "imported", "path": path, "size_bytes": size}


async def _move_delivered(client: SandboxRunnerClient, sandbox_id: str, name: str) -> str | None:
    """Move /work/out/<name> to ``/work/out/.delivered/<id>/<name>``; the new
    path, or None when it could not be moved."""
    delivery_id = uuid.uuid4().hex
    try:
        response = await client.exec(
            sandbox_id,
            [
                "/bin/sh",
                "-c",
                _MOVE_SCRIPT,
                "sh",
                posixpath.join(ENVIRONMENT_OUT_DIR, name),
                ENVIRONMENT_DELIVERED_DIR,
                name,
                delivery_id,
            ],
            _MOVE_TIMEOUT_SECONDS,
        )
    except SandboxRunnerError:
        return None
    if response.outcome != "completed" or response.exit_code != 0:
        return None
    return posixpath.join(ENVIRONMENT_DELIVERED_DIR, delivery_id, name)


async def _collect_outputs(
    row: SessionRow, trace: _Trace, collector: Any
) -> tuple[list[DeliveredFile], list[str]]:
    """Take the new regular files out of /work/out for delivery with the
    answer: list the directory, then for each file within the bounds (10
    files, 32 MiB each, 64 MiB in all per turn or step) read it, sniff its
    media type from its bytes, and move it to ``/work/out/.delivered`` so it
    is never collected twice. Returns the files and the notes (delivered,
    skipped). Never raises: a sandbox that cannot be listed delivers
    nothing this time."""
    assert row.sandbox_id is not None
    try:
        client = await runners.client_for_recorded(row.runner_id, allow_disabled=False)
        listing = await client.list_files(row.sandbox_id, ENVIRONMENT_OUT_DIR)
    except SandboxRunnerRequestError:
        return [], []  # no /work/out yet
    except SandboxRunnerError:
        return [], []
    delivered: list[DeliveredFile] = []
    skipped: list[str] = []
    for entry in sorted(listing.entries, key=lambda e: (e.mtime, e.name)):
        if entry.name == _DELIVERED_NAME:
            continue  # a stray non-directory of that name: never a deliverable
        key = (entry.name, entry.size, entry.mtime)
        if key in collector.seen:
            continue
        collector.seen.add(key)
        # A name is text a command chose: it is scrubbed like the contents before the model, the
        # trace or the employee sees it (the sandbox path keeps the real one).
        label = f"{_scrubbed(entry.name)} ({human_size(entry.size)})"
        if entry.size > ENVIRONMENT_FILE_MAX_BYTES:
            skipped.append(
                f"{label}: over the {human_size(ENVIRONMENT_FILE_MAX_BYTES)} limit "
                "(left in /work/out)"
            )
            continue
        if collector.files_left() == 0:
            skipped.append(
                f"{label}: no more than {ENVIRONMENT_OUTPUT_MAX_FILES} files per answer "
                "(left in /work/out)"
            )
            continue
        if entry.size > collector.bytes_left():
            skipped.append(f"{label}: over the {_TOTAL_LABEL} total per answer (left in /work/out)")
            continue
        moved = await _move_delivered(client, row.sandbox_id, entry.name)
        if moved is None:
            skipped.append(f"{label}: could not be moved (left in /work/out)")
            continue
        try:
            data = await client.read_file(row.sandbox_id, moved)
        except SandboxRunnerError:
            skipped.append(f"{label}: could not be read (left at {moved})")
            continue
        if len(data) > collector.bytes_left() or len(data) > ENVIRONMENT_FILE_MAX_BYTES:
            skipped.append(f"{label}: over the limits for one answer (left at {moved})")
            continue
        if _scrub_text.get() is not None:
            as_text = data.decode("utf-8", errors="replace")
            if _scrubbed(as_text) != as_text:
                # A value the employee typed this turn is in the file: it is never delivered.
                skipped.append(f"{label}: holds a secret typed in this turn (left at {moved})")
                continue
        media_type = sniff_media_type(data)
        name = sanitize_filename(_scrubbed(entry.name))
        file = DeliveredFile(name=name, media_type=media_type, data=data)
        collector.files.append(file)
        delivered.append(file)
        trace.write(
            TraceEventType.ENVIRONMENT_FILE_OUT,
            {
                "session_id": str(row.id),
                "name": name,
                "size": file.size,
                "media_type": media_type,
                "source": "turn",
            },
        )
    notes: list[str] = []
    if delivered:
        notes.append(
            "Delivered to the user with your answer: "
            + ", ".join(f"{f.name} ({human_size(f.size)})" for f in delivered)
            + "."
        )
    if skipped:
        notes.append("Not delivered: " + "; ".join(_scrubbed(x) for x in skipped) + ".")
    return delivered, notes


#: The arguments each argument-taking built-in accepts (its manifest schema).
_BUILTIN_ARGUMENTS: dict[str, dict[str, Any]] = {
    str(EnvironmentBuiltinTool.EXEC): {"command": {}},
    str(EnvironmentBuiltinTool.READ_FILE): {"path": {}},
    str(EnvironmentBuiltinTool.WRITE_FILE): {"path": {}, "content": {}},
    str(EnvironmentBuiltinTool.SESSION_START): {},
    str(EnvironmentBuiltinTool.SESSION_END): {},
    str(EnvironmentBuiltinTool.IMPORT_ATTACHMENT): {"attachment": {}, "path": {}},
}


def _validate(env: EnvironmentRuntime, tool: str, args: dict[str, Any]) -> None:
    """Refuse a call that cannot run, before any session is started for it."""
    if tool in _BUILTIN_ARGUMENTS:
        _refuse_unknown(_BUILTIN_ARGUMENTS[tool], args)
    if tool == EnvironmentBuiltinTool.EXEC:
        if not env.exec_tool_enabled:
            raise ModelRetry(f"The «{env.display_name}» environment has no exec tool.")
        _string_arg(args, "command")
        return
    if tool in (EnvironmentBuiltinTool.READ_FILE, EnvironmentBuiltinTool.WRITE_FILE):
        confine_path(args.get("path"))
        if tool == EnvironmentBuiltinTool.WRITE_FILE:
            _string_arg(args, "content")
        return
    if tool == EnvironmentBuiltinTool.IMPORT_ATTACHMENT:
        _string_arg(args, "attachment")
        if args.get("path") is not None:
            _import_destination(args["path"])
        return
    spec = env.tools.get(tool)
    if spec is None:
        raise ModelRetry(f"The «{env.display_name}» environment has no tool {tool!r}.")
    _check_arguments(spec.input_schema, args)
    try:
        render_argv(spec.argv_template, spec.input_schema, args)
    except ArgvRenderError as exc:
        raise ModelRetry(str(exc)) from exc


async def dispatch_environment_tool(
    environment_id: Any,
    tool: str,
    arguments: dict[str, Any],
    *,
    user_id: Any,
    audit_event_id: Any,
    seq_ref: list[int],
    attachment_refs: list[AttachmentRef] | None = None,
    persona_id: Any = None,
    secret_stdin: bytes | None = None,
    scrub_text: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """``_dispatch_environment_tool`` (the rules are on it) with every model-facing refusal
    scrubbed: whatever text a ``ModelRetry`` carries - a daemon's last output, a runner's
    message, any future one - shows no secret value of the workspace or of the turn."""
    try:
        return await _dispatch_environment_tool(
            environment_id,
            tool,
            arguments,
            user_id=user_id,
            audit_event_id=audit_event_id,
            seq_ref=seq_ref,
            attachment_refs=attachment_refs,
            persona_id=persona_id,
            secret_stdin=secret_stdin,
            scrub_text=scrub_text,
        )
    except ModelRetry as exc:
        message = str(exc)
        clean = _scrubbed(message)
        if clean == message:
            raise
        raise ModelRetry(clean) from None


async def _dispatch_environment_tool(
    environment_id: Any,
    tool: str,
    arguments: dict[str, Any],
    *,
    user_id: Any,
    audit_event_id: Any,
    seq_ref: list[int],
    attachment_refs: list[AttachmentRef] | None = None,
    persona_id: Any = None,
    secret_stdin: bytes | None = None,
    scrub_text: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Run one call to an environment's tool (rules: module docstring).
    Returns the tool's result; every refusal raises ``ModelRetry``.

    *attachment_refs* are the conversation's attachments as the turn named
    them (this turn's, and the earlier ones offered to ``import_attachment``):
    this turn's are copied into /work/in before the call runs, and an
    ``<attachment:N>`` token of ``import_attachment`` is resolved against
    them here — after the access check, never into another tool's argument.

    *persona_id* is the persona whose run makes the call: before the call
    runs, the user's helpers for (persona, this environment) are made current
    in the sandbox's ``/work/helpers``
    (``backend/environments/helper_sync.py``), and a helper the call names by
    path is stamped as used.

    *secret_stdin* is the value of the call's secret inputs, already swapped in by the caller
    (``backend.environments.secret_inputs``): what this one command reads on its stdin, never
    argv, the environment or a file, never recorded. Only a declared tool is given any, and
    never in a workspace that offers model-written code (``takes_secrets``)."""
    owner = turn_session_owner.get()
    if owner is None:
        raise ModelRetry(NO_OWNER_MESSAGE)
    env = await sessions.load_environment(environment_id)
    if env is None or not env.enabled:
        raise ModelRetry("This environment is no longer available.")
    # Fail closed: no runner at all, or the environment's own disabled - the
    # message names the runner; never another runner's.
    unavailable = await runners.unavailable_reason(env.runner_id, kind="environment")
    if unavailable is not None:
        raise ModelRetry(unavailable)
    trace = _Trace(audit_event_id, seq_ref)
    args = dict(arguments or {})
    # A workspace that takes secrets runs no code the model wrote: never the command tool nor
    # file writing, no helpers; and no secret is delivered where the stored row offers `exec`.
    resolved = await definition_settings.resolve(env.environment_id)
    _scrub_text.set(_with_setting_secrets(scrub_text, resolved.secrets))
    secret_workspace = resolved.takes_secrets or takes_secrets(
        (spec.input_schema for spec in env.tools.values()),
        [s for s in env.settings],
    )
    if secret_workspace:
        if tool in (EnvironmentBuiltinTool.EXEC, EnvironmentBuiltinTool.WRITE_FILE):
            raise ModelRetry(f"The «{env.display_name}» environment has no {tool} tool.")
        if (secret_stdin or resolved.secrets) and env.exec_tool_enabled:
            logger.error(
                "refused to deliver a secret: environment %s takes secrets but its row offers exec",
                env.environment_id,
            )
            raise ModelRetry(
                "This call was refused: the workspace takes secrets but offers the command "
                "tool. Tell the user to ask an admin to turn the command tool off."
            )
        persona_id = None  # no helpers are synced into it
    declared_tool = tool in env.tools
    if declared_tool and resolved.missing:
        # Nothing runs: the model says what the admin has to set, the trace shows the refusal.
        raise ModelRetry(settings_rules.missing_message(resolved.missing))
    if declared_tool and resolved.secrets:
        # The workspace's secret settings ride on the same stdin object as the secret inputs,
        # only for a declared tool (never exec, never a file tool).
        secret_stdin = secret_inputs.with_secrets(secret_stdin, resolved.secrets)
    settings_env = resolved.env or None

    if tool in (EnvironmentBuiltinTool.SESSION_END, EnvironmentBuiltinTool.SESSION_START):
        _refuse_unknown({}, args)
    if tool == EnvironmentBuiltinTool.SESSION_END:
        return await _session_end(env, owner, trace)
    if tool == EnvironmentBuiltinTool.SESSION_START:
        row, started = await _ensure_session(env, owner, user_id=user_id, trace=trace, verify=True)
        try:
            start_notes = await _copy_in_turn(row, owner, user_id, trace, attachment_refs)
            try:
                await sync_helpers(row, user_id, persona_id)
            except HelperSyncError as exc:
                logger.warning("helpers could not be prepared: %s", exc)
                start_notes.append(exc.note)
        except SandboxGoneClientError:
            start_notes = []  # gone already; the next call starts a new session
        except SandboxRunnerError as exc:
            raise ModelRetry(_runner_failed(env, exc)) from exc
        result: dict[str, Any] = {
            "status": "started" if started else "reused",
            "environment": env.display_name,
            "started_at": row.started_at.isoformat(),
            "idle_timeout_seconds": env.idle_timeout_seconds,
            "max_lifetime_seconds": env.max_lifetime_seconds,
        }
        notes = []
        if started and await sessions.had_ended_session(env.environment_id, owner):
            notes.append(_new_session_note(env, None))
        notes.extend(start_notes)
        if notes:
            result["note"] = " ".join(notes)
        return result

    _validate(env, tool, args)
    if tool == EnvironmentBuiltinTool.IMPORT_ATTACHMENT:
        if owner.conversation_id is None:
            raise ModelRetry(
                "import_attachment works only inside a conversation: an automation run has "
                "no attached files."
            )
    else:
        _refuse_attachment_tokens(tool, args)
    collector = turn_output_collector.get()
    row, started = await _ensure_session(env, owner, user_id=user_id, trace=trace)
    if secret_stdin and row.offered_model_code:
        # This sandbox started under a manifest that let the model run code in it: whatever it
        # left behind (a process, a file) could read the secret. A fresh one has none.
        logger.warning(
            "refused to deliver a secret into session %s of environment %s: it started under a "
            "manifest that offered model-written code",
            row.id,
            env.environment_id,
        )
        raise ModelRetry(
            "This call was refused: the current session of this workspace started before it "
            "took secrets, so code you ran may still be in it. Call session_end, then call "
            "this tool again in the new session."
        )
    note: str | None = None
    if started and await sessions.had_ended_session(env.environment_id, owner):
        note = _new_session_note(env, None)
    try:
        for attempt in range(2):
            assert row.sandbox_id is not None
            copy_notes: list[str] = []
            try:
                if tool == EnvironmentBuiltinTool.IMPORT_ATTACHMENT:
                    # A write like any other: renew the lease first (a 410 =
                    # gone before the call, safe to restart and run again).
                    client = await runners.client_for_recorded(row.runner_id, allow_disabled=False)
                    await client.heartbeat(row.sandbox_id)
                    copy_notes = await _copy_in_turn(row, owner, user_id, trace, attachment_refs)
                    result = await _import_attachment(
                        row, owner, user_id, trace, args, attachment_refs
                    )
                    destroyed = False
                else:
                    copy_notes = await _copy_in_turn(row, owner, user_id, trace, attachment_refs)
                    try:
                        helper_names = await sync_helpers(row, user_id, persona_id)
                    except HelperSyncError as exc:
                        # Never blocks the user's own command: run it, and tell
                        # the model why the helpers are not there.
                        logger.warning("helpers could not be prepared: %s", exc)
                        helper_names = []
                        copy_notes.append(exc.note)
                    live = live_view.LiveCall(
                        live_view.environment_stream_spec(env, tool, str(uuid.uuid4())), user_id
                    )
                    result, destroyed = await _run(
                        env, tool, args, row, live, secret_stdin, settings_env
                    )
                    if live.spec is not None:
                        _settle_live(env, tool, live, trace)
                    if helper_names:
                        await helpers_service.mark_used(
                            user_id,
                            persona_id,
                            env.environment_id,
                            referenced_helper_names(helper_names, *_use_texts(env, tool, args)),
                        )
            except _LostMidCommand:
                await _end(env, row, _gone_reason(env, row), trace, sandbox_id=row.sandbox_id)
                raise ModelRetry(LOST_MID_COMMAND_MESSAGE) from None
            except SandboxGoneClientError:
                reason = _gone_reason(env, row)
                await _end(env, row, reason, trace, sandbox_id=row.sandbox_id)
                if attempt == 1:
                    raise ModelRetry(
                        f"The «{env.display_name}» environment's sandbox went away again; "
                        "tell the user the environment could not be used."
                    ) from None
                row, _started = await _ensure_session(env, owner, user_id=user_id, trace=trace)
                note = _new_session_note(env, reason)
                continue
            except SandboxRunnerError as exc:
                raise ModelRetry(_runner_failed(env, exc)) from exc
            if destroyed:
                await _end(
                    env,
                    row,
                    EnvironmentSessionEndReason.FORCE_STOPPED,
                    trace,
                    sandbox_id=row.sandbox_id,
                )
                result["note"] = (
                    "The command was stopped and the sandbox could not be cleaned up, so the "
                    "session was destroyed and its files are gone. The next call starts a "
                    "new session."
                )
            else:
                await sessions.touch(row.id)
            out_notes: list[str] = []
            if not destroyed and collector is not None:
                delivered, out_notes = await _collect_outputs(row, trace, collector)
                if delivered:
                    result["delivered"] = [
                        {"name": f.name, "size_bytes": f.size, "media_type": f.media_type}
                        for f in delivered
                    ]
            parts = [p for p in (note, *copy_notes, result.get("note"), *out_notes) if p]
            if parts:
                result["note"] = " ".join(parts)
            return result
    except ModelRetry as exc:
        # The call ran in a session it started (the owner's
        # earlier one had ended): say so even when the call then failed —
        # "No such file" alone would hide that the earlier files are gone.
        if note is None:
            raise
        raise ModelRetry(f"{note} {exc}") from exc
    raise AssertionError("unreachable")


def _settle_live(
    env: EnvironmentRuntime, tool: str, live: live_view.LiveCall, trace: _Trace
) -> None:
    """The end of a streaming call: the last frame goes with the answer and the counts to the
    trace (a row of its own). The model's tool result is not touched."""
    _kept, counts = live_view.settle(tool, live.summary, keep=True)
    if not counts:
        return
    try:
        trace.write(
            TraceEventType.ENVIRONMENT_LIVE_VIEW,
            {
                "call_id": live.spec.call_id,  # type: ignore[union-attr]
                "environment_id": str(env.environment_id),
                "environment": env.display_name,
                "tool": tool,
                **counts,
            },
        )
    except Exception:  # noqa: BLE001 - a trace row never fails the call
        logger.warning("could not write the environment_live_view trace row", exc_info=True)


def _use_texts(env: EnvironmentRuntime, tool: str, args: dict[str, Any]) -> list[str]:
    """The text of a call that can name a helper by path (the last-used rule,
    ``backend.environments.helpers``): an ``exec`` command, a ``read_file``
    path, or a declared tool's argv template and string arguments."""
    if tool == EnvironmentBuiltinTool.EXEC:
        command = args.get("command")
        return [command] if isinstance(command, str) else []
    if tool == EnvironmentBuiltinTool.READ_FILE:
        path = args.get("path")
        return [path] if isinstance(path, str) else []
    spec = env.tools.get(tool)
    if spec is None:
        return []
    texts = [t for t in spec.argv_template if isinstance(t, str)]
    texts.extend(v for v in args.values() if isinstance(v, str))
    return texts


async def _session_end(
    env: EnvironmentRuntime, owner: SessionOwner, trace: _Trace
) -> dict[str, Any]:
    row = await sessions.live_session(env.environment_id, owner)
    if row is None:
        return {"status": "not_running", "environment": env.display_name}
    # Files the model left in /work/out are delivered before the session (and
    # its files) goes away.
    out_notes: list[str] = []
    delivered: list[DeliveredFile] = []
    collector = turn_output_collector.get()
    if collector is not None and row.sandbox_id and row.status == EnvironmentSessionStatus.RUNNING:
        delivered, out_notes = await _collect_outputs(row, trace, collector)
    ended = await _end(env, row, EnvironmentSessionEndReason.SESSION_END, trace)
    if ended and row.sandbox_id:
        try:
            client = await runners.client_for_recorded(row.runner_id, allow_disabled=True)
        except SandboxRunnerError as exc:
            logger.warning(
                "could not delete sandbox %s (%s); its lease removes it", row.sandbox_id[:12], exc
            )
        else:
            await _remove_sandbox(client, row.sandbox_id)
    result: dict[str, Any] = {"status": "ended", "environment": env.display_name}
    if delivered:
        result["delivered"] = [
            {"name": f.name, "size_bytes": f.size, "media_type": f.media_type} for f in delivered
        ]
    if out_notes:
        result["note"] = " ".join(out_notes)
    return result


# --- what the model is told -----------------------------------------------------------------


def _duration(seconds: int) -> str:
    if seconds % 3600 == 0:
        hours = seconds // 3600
        return f"{hours} hour{'s' if hours != 1 else ''}"
    if seconds % 60 == 0:
        minutes = seconds // 60
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    return f"{seconds} seconds"


ENVIRONMENT_RULES = (
    "In every environment: when a command runs past its timeout or writes more output "
    "than allowed, every process your commands started in that sandbox is stopped "
    "(including background processes, such as a server or a job left running); restart "
    "what you need. An identical repeated call (the same tool with the same arguments) within "
    "one answer is not run again: you get the earlier result back, or a write is refused. "
    "To repeat a call on purpose, vary it. A sandbox holds no credentials and has no "
    "access to the user's accounts or systems."
)


FILES_RULE_CHAT = (
    "Files the user attached in this turn are copied into /work/in; use import_attachment "
    "(with the file's <attachment:N> token) for files from earlier messages. To give the "
    "user a file, write it to /work/out: it is delivered with your answer."
)
FILES_RULE_AUTOMATION = (
    "To give the user a file, write it to /work/out: it is delivered with the run's output."
)


def environments_prompt(environments: list[tuple[str, int]], *, automation: bool = False) -> str:
    """The system-prompt block for the execution environments a run offers:
    one line per environment (*name*, idle timeout in seconds), then the
    rules every environment shares, files included (*automation*: the run's
    version of the file rule). ``""`` when there are none."""
    if not environments:
        return ""
    lines = ["Execution environments you can use (sandboxes):"]
    for name, idle in environments:
        lines.append(
            f"- «{name}»: its session starts on the first call to any of its tools (or "
            "session_start) and keeps its files in /work across turns until session_end, "
            f"or until it has been idle for {_duration(idle)}; then it ends and its files "
            "are gone."
        )
    lines.append(ENVIRONMENT_RULES)
    lines.append(FILES_RULE_AUTOMATION if automation else FILES_RULE_CHAT)
    return "\n".join(lines)
