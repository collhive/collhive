"""The admin's running-sandboxes list and its Stop.

The REST adapter (``backend/api/admin/execution_environments.py``) and the
Admin Assistant tools (``backend/admin_agent/tools/environment_sessions.py``)
both call these functions, so both entry paths read the same rows and write
the same audit.

``environment_sessions`` is the shared truth, so the list works from any
backend replica; the runner's lease stays the authority on liveness (a row
may outlive a sandbox the lease just removed, until the next call or the
reconcile pass notices).

**The list** is the sessions that are not ended (``starting`` or
``running``), optionally one environment's. A row names its owner by kind and
id only (``conversation`` | ``automation_run``): never a conversation's title
or any of its content. Each row carries the environment's current idle
timeout and maximum lifetime and the two computed expiry times.

**Stop** follows this order, so no transaction is open during the
runner call: the session ends (``admin_stopped``, committed), the
``audit_admin_actions`` row is written, then — outside any session — the
``environment_session_ended`` trace is written and the sandbox is deleted
through the runner, best effort and bounded (``remove_sandboxes``; the
runner's lease, and the orchestrator's reconcile of a sandbox no live session
names, are the backstop). Stopping a session that already ended is
idempotent: 200 with its state and ``stopped=False``. Only an unknown id is a
``NotFoundError`` (404).

**The View page** — ``get_session_detail``: one session, live or
ended, from stored records plus (running only) the runner's live reading.
Overview, Activity and Files in/out are read from Postgres, so they work for
an ended session too and never call the runner. Attribution:

- *Activity* = ``audit_tool_call_steps`` rows naming the session
  (``environment_session_id``, set by the environment dispatch when it writes
  the step): exact, no parent row needed, and a turn in progress shows its
  calls as they are written. Rows written before migration 0145 have no
  session id; for those only, a fallback attributes the environment's steps
  whose parent ``audit_tool_calls`` row belongs to the session's owner (same
  conversation; or, for an automation run, same user and automation instance)
  and whose time falls from the session's start to the start of the owner's
  next session of the environment (a conversation's next session; an
  automation instance's next session of any of its runs), or, when none
  started, to ``ENVIRONMENT_SESSION_ACTIVITY_GRACE_SECONDS`` after it ended.
  The fallback needs the parent row, written when its turn finishes, so a
  pre-migration turn shows up once it ends.
- *Files in / out* = the ``environment_file_in`` / ``environment_file_out``
  trace events carrying the session's id (exact).

Names, sizes, times and tool names only: no arguments, results, file
contents or conversation titles. The live part (``EnvironmentSessionLive``:
resources and processes) is read from the runner without any transaction
open; every runner failure is a state, never an exception. "Recently ended"
is ``list_ended_sessions``.

What the model sees: nothing is pushed to it. A stopped session has no live
row, so its next call starts a fresh session whose result says the earlier
files are gone; a command running in the sandbox when it was stopped is told
the sandbox was lost while it ran.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import func, select

from backend.constants import (
    ENVIRONMENT_SESSION_ACTIVITY_GRACE_SECONDS,
    ENVIRONMENT_SESSION_ENDED_PAGE_SIZE,
    ENVIRONMENT_SESSION_ENDED_PAGE_SIZE_MAX,
    ENVIRONMENT_SESSION_ENDED_WINDOW_DAYS,
    ENVIRONMENT_SESSION_VIEW_LIST_MAX,
    SERVICE_DAEMON_STATUS_LOG_CHARS,
)
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    AuditStepStatus,
    EnvironmentSessionEndReason,
    EnvironmentSessionStatus,
    TraceEventType,
)
from backend.db.models.automations import AutomationRun
from backend.db.models.configuration import McpServer
from backend.db.models.environments import (
    EnvironmentBuild,
    EnvironmentSession,
    ExecutionEnvironment,
)
from backend.db.models.governance import AgentTraceEvent, AuditEvent, AuditToolCallStep
from backend.db.models.identity import User
from backend.environments.image import definition_image_hash
from backend.sandbox_runner.client import (
    SandboxGoneClientError,
    SandboxRunnerError,
    SandboxRunnerNotConfiguredError,
    SandboxRunnerRequestError,
)
from backend.schemas.execution_environments import (
    EnvironmentEndedSessionPage,
    EnvironmentEndedSessionSummary,
    EnvironmentSessionCall,
    EnvironmentSessionDaemon,
    EnvironmentSessionDaemonList,
    EnvironmentSessionDaemonsRestarted,
    EnvironmentSessionDetail,
    EnvironmentSessionEnvironment,
    EnvironmentSessionFileIn,
    EnvironmentSessionFileOut,
    EnvironmentSessionLive,
    EnvironmentSessionStopResponse,
    EnvironmentSessionSummary,
    EnvironmentSessionUser,
    SandboxProcessRow,
    SandboxResources,
    SandboxSettings,
)
from backend.services import definition_settings, sandbox_runners
from backend.services import environment_sessions as sessions
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import ConflictError, NotFoundError
from backend.services.secret_store import redact_secrets
from backend.telemetry.writer import write_admin_action

# Literal forms (not bind parameters) so the planner can use the partial
# expression index ``ix_audit_trace_events_env_file_session`` (migration 0145)
# even in a generic plan.
_FILE_EVENTS_ONLY = sa.text(
    "audit_trace_events.event_type IN ('environment_file_in', 'environment_file_out')"
)
_TRACE_SESSION_ID = sa.literal_column("(audit_trace_events.payload->>'session_id')")

_NOT_FOUND = "Environment session not found"
_ENDED = EnvironmentSessionStatus.ENDED.value


async def list_live_sessions(environment_id: UUID | None = None) -> list[EnvironmentSessionSummary]:
    """The live sessions (``starting`` or ``running``), newest first —
    one environment's when *environment_id* is given. No conversation
    content or title."""
    stmt = (
        select(EnvironmentSession, McpServer, ExecutionEnvironment, User)
        .join(ExecutionEnvironment, ExecutionEnvironment.id == EnvironmentSession.environment_id)
        .join(McpServer, McpServer.id == EnvironmentSession.environment_id)
        .join(User, User.id == EnvironmentSession.user_id)
        .where(EnvironmentSession.status != _ENDED)
        .order_by(EnvironmentSession.started_at.desc(), EnvironmentSession.id)
    )
    if environment_id is not None:
        stmt = stmt.where(EnvironmentSession.environment_id == environment_id)
    async with session() as db:
        rows = (await db.execute(stmt)).all()
    with_daemons = await _sessions_with_daemons([(s, env) for s, _server, env, _user in rows])
    return [
        EnvironmentSessionSummary(
            id=s.id,
            has_daemons=s.id in with_daemons,
            environment=EnvironmentSessionEnvironment(
                id=server.id, display_name=server.display_name
            ),
            user=EnvironmentSessionUser(
                id=user.id, email=user.email, display_name=user.display_name
            ),
            owner_kind="conversation" if s.conversation_id is not None else "automation_run",
            owner_id=s.conversation_id if s.conversation_id is not None else s.automation_run_id,
            status=s.status,
            started_at=s.started_at,
            last_used_at=s.last_used_at,
            idle_timeout_seconds=env.idle_timeout_seconds,
            max_lifetime_seconds=env.max_lifetime_seconds,
            idle_expires_at=s.last_used_at + timedelta(seconds=env.idle_timeout_seconds),
            lifetime_expires_at=s.started_at + timedelta(seconds=env.max_lifetime_seconds),
        )
        for s, server, env, user in rows
    ]


async def _sessions_with_daemons(pairs: list[tuple[Any, Any]]) -> set[UUID]:
    """The ids of the sessions whose sandbox started on an image that declares daemons: the
    build of the session's own ``definition_hash`` carries the daemons it was frozen with (the
    environment's current ones may have changed since)."""
    if not pairs:
        return set()
    async with session() as db:
        built = (
            await db.execute(
                select(EnvironmentBuild.environment_id, EnvironmentBuild.image_hash).where(
                    EnvironmentBuild.environment_id.in_({s.environment_id for s, _env in pairs}),
                    EnvironmentBuild.daemons.is_not(None),
                )
            )
        ).all()
    have = {(environment_id, image_hash) for environment_id, image_hash in built}
    return {s.id for s, _env in pairs if (s.environment_id, s.definition_hash) in have}


def _clean_log(text: str, secrets: dict[str, str] | None = None) -> str:
    """A daemon's output for the page: the workspace's secret setting values replaced, control
    characters (but newline and tab) removed, so a terminal escape in it never reaches a reader,
    and only the end of it."""
    if secrets:
        text = redact_secrets(text, secrets)
    cleaned = "".join(c for c in text if c in "\n\t" or (c.isprintable() and c != "\x7f"))
    return cleaned[-SERVICE_DAEMON_STATUS_LOG_CHARS:]


async def _secret_values(environment_id: UUID) -> dict[str, str]:
    """The workspace's secret setting values, for scrubbing what a daemon printed."""
    try:
        return (await definition_settings.resolve(environment_id)).secrets
    except NotFoundError:
        return {}


def _daemon_rows(
    listed: list[Any], secrets: dict[str, str] | None = None
) -> list[EnvironmentSessionDaemon]:
    return [
        EnvironmentSessionDaemon(
            name=d.name,
            state=d.state,
            generation=d.generation,
            restart_count=d.restart_count,
            last_exit_code=d.last_exit_code,
            log_tail=_clean_log(d.log_tail, secrets),
        )
        for d in listed
    ]


def ended_window_cutoff(now=None):
    """The start of the Recently ended window, on the database's own clock.

    An absolute number of hours: a ``days`` interval is calendar arithmetic in
    the session TimeZone and stretches by an hour across a DST change.
    A bound ``timedelta`` would not do: asyncpg encodes it as days + microseconds,
    which is the same calendar arithmetic, so the hours are built in SQL."""
    hours = 24 * ENVIRONMENT_SESSION_ENDED_WINDOW_DAYS
    return (func.now() if now is None else now) - func.make_interval(0, 0, 0, 0, hours)


async def list_ended_sessions(
    limit: int = ENVIRONMENT_SESSION_ENDED_PAGE_SIZE, offset: int = 0
) -> EnvironmentEndedSessionPage:
    """The sessions that ended within the last
    ``ENVIRONMENT_SESSION_ENDED_WINDOW_DAYS`` days, newest first, one page
    (``limit`` is clamped to ``ENVIRONMENT_SESSION_ENDED_PAGE_SIZE_MAX``).
    Older ended rows are kept; their View links keep working. No content."""
    limit = max(1, min(limit, ENVIRONMENT_SESSION_ENDED_PAGE_SIZE_MAX))
    offset = max(0, offset)
    async with session() as db:
        # The database's own clock, like every session timestamp.
        cutoff = ended_window_cutoff()
        # Literal status (not a bind parameter) so the planner can prove the
        # partial index ``ix_environment_sessions_ended_at`` applies even in a
        # generic plan (migration 0145).
        recent = sa.and_(
            sa.text("environment_sessions.status = 'ended'"),
            EnvironmentSession.ended_at >= cutoff,
        )
        total = (
            await db.scalar(select(func.count()).select_from(EnvironmentSession).where(recent)) or 0
        )
        rows = (
            await db.execute(
                select(EnvironmentSession, McpServer, User)
                .join(McpServer, McpServer.id == EnvironmentSession.environment_id)
                .join(User, User.id == EnvironmentSession.user_id)
                .where(recent)
                .order_by(EnvironmentSession.ended_at.desc(), EnvironmentSession.id)
                .limit(limit)
                .offset(offset)
            )
        ).all()
    return EnvironmentEndedSessionPage(
        items=[
            EnvironmentEndedSessionSummary(
                id=s.id,
                environment=EnvironmentSessionEnvironment(
                    id=server.id, display_name=server.display_name
                ),
                user=EnvironmentSessionUser(
                    id=user.id, email=user.email, display_name=user.display_name
                ),
                owner_kind="conversation" if s.conversation_id is not None else "automation_run",
                owner_id=s.conversation_id
                if s.conversation_id is not None
                else s.automation_run_id,
                started_at=s.started_at,
                last_used_at=s.last_used_at,
                ended_at=s.ended_at,
                ended_reason=s.ended_reason,
            )
            for s, server, user in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
        window_days=ENVIRONMENT_SESSION_ENDED_WINDOW_DAYS,
    )


def _owner_filter(row: EnvironmentSession, instance_id: UUID | None):
    """Which ``audit_tool_calls`` rows are the session's owner's."""
    if row.conversation_id is not None:
        return AuditEvent.conversation_id == row.conversation_id
    return (AuditEvent.user_id == row.user_id) & (AuditEvent.automation_instance_id == instance_id)


async def _activity(
    db, row: EnvironmentSession, instance_id: UUID | None
) -> tuple[list[EnvironmentSessionCall], bool]:
    """The session's tool calls (module docstring), newest first."""
    if row.conversation_id is not None:
        owner_next = select(func.min(EnvironmentSession.started_at)).where(
            EnvironmentSession.conversation_id == row.conversation_id
        )
    else:
        # The owner's next session = any session of a run of the same
        # automation instance (a loop starts a new run per iteration).
        owner_next = (
            select(func.min(EnvironmentSession.started_at))
            .join(AutomationRun, AutomationRun.id == EnvironmentSession.automation_run_id)
            .where(AutomationRun.instance_id == instance_id)
        )
    owner_next = owner_next.where(EnvironmentSession.environment_id == row.environment_id).where(
        EnvironmentSession.started_at > row.started_at
    )
    upper = await db.scalar(owner_next)
    if upper is None and row.ended_at is not None:
        upper = row.ended_at + timedelta(seconds=ENVIRONMENT_SESSION_ACTIVITY_GRACE_SECONDS)
    legacy = (
        (AuditToolCallStep.environment_session_id.is_(None))
        & (AuditToolCallStep.mcp_server_id == row.environment_id)
        & (AuditToolCallStep.timestamp >= row.started_at)
        & _owner_filter(row, instance_id)
    )
    if upper is not None:
        legacy = legacy & (AuditToolCallStep.timestamp < upper)
    stmt = (
        select(
            AuditToolCallStep.timestamp,
            AuditToolCallStep.mcp_tool,
            AuditToolCallStep.latency_ms,
            AuditToolCallStep.status,
        )
        .outerjoin(AuditEvent, AuditEvent.id == AuditToolCallStep.audit_tool_call_id)
        .where((AuditToolCallStep.environment_session_id == row.id) | legacy)
        .order_by(AuditToolCallStep.timestamp.desc(), AuditToolCallStep.position.desc())
        .limit(ENVIRONMENT_SESSION_VIEW_LIST_MAX + 1)
    )
    found = (await db.execute(stmt)).all()
    calls = [
        EnvironmentSessionCall(
            at=at,
            tool=tool,
            duration_ms=latency,
            status=status,
            ok=status == AuditStepStatus.SUCCESS.value,
        )
        for at, tool, latency, status in found[:ENVIRONMENT_SESSION_VIEW_LIST_MAX]
    ]
    return calls, len(found) > ENVIRONMENT_SESSION_VIEW_LIST_MAX


async def _file_events(db, session_id: UUID, event: TraceEventType) -> tuple[list, bool]:
    """The session's ``environment_file_in`` / ``_out`` trace payloads, newest first."""
    found = (
        await db.execute(
            select(AgentTraceEvent.timestamp, AgentTraceEvent.payload)
            .where(AgentTraceEvent.event_type == event.value)
            .where(_FILE_EVENTS_ONLY)
            .where(_TRACE_SESSION_ID == str(session_id))
            .order_by(AgentTraceEvent.timestamp.desc(), AgentTraceEvent.sequence.desc())
            .limit(ENVIRONMENT_SESSION_VIEW_LIST_MAX + 1)
        )
    ).all()
    return found[:ENVIRONMENT_SESSION_VIEW_LIST_MAX], len(found) > ENVIRONMENT_SESSION_VIEW_LIST_MAX


def _size(payload: dict) -> int:
    value = payload.get("size")
    return value if isinstance(value, int) and value >= 0 else 0


async def _attempt(call):
    """The awaited result, or the runner error it raised (any other error is a
    programming error and propagates)."""
    try:
        return await call
    except SandboxRunnerError as exc:
        return exc


async def _own_settings(client, sandbox_id: str) -> SandboxSettings | None:
    """The sandbox's own lease and network from the runner's list, or None
    when the runner cannot say (an older runner, an error, not listed)."""
    try:
        listed = await client.list_sandboxes()
    except SandboxRunnerError:
        return None
    for info in listed:
        if info.sandbox_id == sandbox_id:
            if info.idle_ttl is None or info.max_lifetime is None:
                return None
            return SandboxSettings(
                idle_timeout_seconds=info.idle_ttl,
                max_lifetime_seconds=info.max_lifetime,
                internet_access=info.internet_access,
            )
    return None


async def _live(
    sandbox_id: str | None, runner_id: UUID | None, environment_id: UUID | None = None
) -> EnvironmentSessionLive:
    """The reading of a running sandbox by the runner it is on (the one recorded in
    its row). Every failure is a state."""
    if sandbox_id is None:
        return EnvironmentSessionLive(state="starting")
    try:
        client = await sandbox_runners.client_for_recorded(runner_id, allow_disabled=True)
    except SandboxRunnerNotConfiguredError as exc:
        return EnvironmentSessionLive(state="not_configured", message=str(exc))
    except SandboxRunnerError as exc:
        return EnvironmentSessionLive(state="unavailable", message=str(exc))
    # One after the other, never together: the disk reading runs `df` inside
    # the sandbox, which the process list would otherwise show.
    processes = await _attempt(client.sandbox_processes(sandbox_id))
    stats = await _attempt(client.sandbox_stats(sandbox_id))
    daemons = await _attempt(client.list_daemons(sandbox_id))
    errors = [e for e in (stats, processes) if isinstance(e, BaseException)]
    if any(isinstance(e, SandboxGoneClientError) for e in errors):
        return EnvironmentSessionLive(
            state="gone", message="The sandbox is no longer running on the runner."
        )
    if len(errors) == 2:
        return EnvironmentSessionLive(state="unavailable", message=str(errors[0]))
    message = None
    if isinstance(stats, BaseException):
        message = f"Resource use could not be read: {stats}"
    elif isinstance(processes, BaseException):
        message = f"Processes could not be read: {processes}"
    return EnvironmentSessionLive(
        state="available",
        message=message,
        resources=None
        if isinstance(stats, BaseException)
        else SandboxResources(**stats.model_dump()),
        processes=None
        if isinstance(processes, BaseException)
        else [SandboxProcessRow(**p.model_dump()) for p in processes.processes],
        processes_truncated=False if isinstance(processes, BaseException) else processes.truncated,
        daemons=(
            _daemon_rows(daemons, await _secret_values(environment_id) if environment_id else None)
            if not isinstance(daemons, BaseException) and daemons
            else None
        ),
        settings=await _own_settings(client, sandbox_id),
    )


async def get_session_detail(session_id: UUID) -> EnvironmentSessionDetail:
    """One sandbox's View page (module docstring). ``NotFoundError`` (404)
    for an unknown id. Works for an ended session (no ``live``)."""
    async with session() as db:
        found = (
            await db.execute(
                select(EnvironmentSession, McpServer, ExecutionEnvironment, User)
                .join(
                    ExecutionEnvironment,
                    ExecutionEnvironment.id == EnvironmentSession.environment_id,
                )
                .join(McpServer, McpServer.id == EnvironmentSession.environment_id)
                .join(User, User.id == EnvironmentSession.user_id)
                .where(EnvironmentSession.id == session_id)
            )
        ).first()
        if found is None:
            raise NotFoundError(_NOT_FOUND)
        s, server, env, user = found
        instance_id = None
        if s.automation_run_id is not None:
            instance_id = await db.scalar(
                select(AutomationRun.instance_id).where(AutomationRun.id == s.automation_run_id)
            )
        calls, calls_truncated = await _activity(db, s, instance_id)
        files_in, in_truncated = await _file_events(db, s.id, TraceEventType.ENVIRONMENT_FILE_IN)
        files_out, out_truncated = await _file_events(db, s.id, TraceEventType.ENVIRONMENT_FILE_OUT)
    # The transaction is closed before the runner is asked.
    current_hash = definition_image_hash(env)
    live = None if s.status == _ENDED else await _live(s.sandbox_id, s.runner_id, s.environment_id)
    # A running sandbox's own limits when the runner said them; else the
    # environment's current ones.
    own = live.settings if live is not None else None
    idle_seconds = own.idle_timeout_seconds if own else env.idle_timeout_seconds
    lifetime_seconds = own.max_lifetime_seconds if own else env.max_lifetime_seconds
    return EnvironmentSessionDetail(
        id=s.id,
        environment=EnvironmentSessionEnvironment(id=server.id, display_name=server.display_name),
        user=EnvironmentSessionUser(id=user.id, email=user.email, display_name=user.display_name),
        owner_kind="conversation" if s.conversation_id is not None else "automation_run",
        owner_id=s.conversation_id if s.conversation_id is not None else s.automation_run_id,
        status=s.status,
        started_at=s.started_at,
        last_used_at=s.last_used_at,
        ended_at=s.ended_at,
        ended_reason=s.ended_reason,
        definition_hash=s.definition_hash,
        current_definition_hash=current_hash,
        on_older_version=s.definition_hash != current_hash,
        internet_access=env.internet_access,
        idle_timeout_seconds=env.idle_timeout_seconds,
        max_lifetime_seconds=env.max_lifetime_seconds,
        idle_expires_at=None
        if s.status == _ENDED
        else s.last_used_at + timedelta(seconds=idle_seconds),
        lifetime_expires_at=None
        if s.status == _ENDED
        else s.started_at + timedelta(seconds=lifetime_seconds),
        activity=calls,
        activity_truncated=calls_truncated,
        files_in=[
            EnvironmentSessionFileIn(
                at=at,
                name=str(payload.get("name", "")),
                size=_size(payload),
                via="import_attachment" if payload.get("source") == "import" else "message",
            )
            for at, payload in files_in
        ],
        files_in_truncated=in_truncated,
        files_out=[
            EnvironmentSessionFileOut(at=at, name=str(payload.get("name", "")), size=_size(payload))
            for at, payload in files_out
        ],
        files_out_truncated=out_truncated,
        live=live,
    )


async def get_session_daemons(session_id: UUID) -> EnvironmentSessionDaemonList:
    """The background processes (daemons) of a running sandbox, read from its runner now (state,
    generation, restarts, last exit code, log tail). ``NotFoundError`` for an unknown id,
    ``ConflictError`` for a session that ended or a runner that cannot say."""
    row = await sessions.get_session(session_id)
    if row is None:
        raise NotFoundError(_NOT_FOUND)
    if row.status == EnvironmentSessionStatus.ENDED or row.sandbox_id is None:
        raise ConflictError("The sandbox is not running.")
    try:
        client = await sandbox_runners.client_for_recorded(row.runner_id, allow_disabled=True)
        listed = await client.list_daemons(row.sandbox_id)
    except SandboxGoneClientError as exc:
        raise ConflictError("The sandbox is no longer running on the runner.") from exc
    except SandboxRunnerError as exc:
        raise ConflictError(f"The runner could not be reached: {exc}") from exc
    return EnvironmentSessionDaemonList(
        id=row.id, daemons=_daemon_rows(listed, await _secret_values(row.environment_id))
    )


async def restart_session_daemons(
    actor: Actor, session_id: UUID
) -> EnvironmentSessionDaemonsRestarted:
    """Restart the background processes (daemons) of a running sandbox: the sandbox and its
    ``/work`` stay, the commands running keep running, and the next call waits for them to be
    ready again (and is told they were restarted). ``NotFoundError`` for an unknown id,
    ``ConflictError`` (409) for a session that ended, a sandbox the runner no longer has, one
    with no daemons, or a runner that cannot be reached. Audited as
    ``environment_session_daemons_restarted``."""
    row = await sessions.get_session(session_id)
    if row is None:
        raise NotFoundError(_NOT_FOUND)
    if row.status == EnvironmentSessionStatus.ENDED or row.sandbox_id is None:
        raise ConflictError("The sandbox is not running.")
    try:
        client = await sandbox_runners.client_for_recorded(row.runner_id, allow_disabled=True)
        restarted = await client.restart_daemons(row.sandbox_id)
    except SandboxGoneClientError as exc:
        raise ConflictError("The sandbox is no longer running on the runner.") from exc
    except SandboxRunnerRequestError as exc:
        if exc.status_code == 409:
            raise ConflictError("The sandbox has no background processes.") from exc
        raise ConflictError(f"The runner refused the restart: {exc}") from exc
    except SandboxRunnerError as exc:
        raise ConflictError(f"The runner could not be reached: {exc}") from exc
    write_admin_action(
        admin_user_id=actor.id,
        action_type=AdminActionType.ENVIRONMENT_SESSION_DAEMONS_RESTARTED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={
            "session_id": str(row.id),
            "environment_id": str(row.environment_id),
            "user_id": str(row.user_id),
            "daemons": [d.name for d in restarted],
        },
        tables_written=["environment_sessions"],
    )
    return EnvironmentSessionDaemonsRestarted(
        id=row.id, daemons=_daemon_rows(restarted, await _secret_values(row.environment_id))
    )


def _stop_response(row: sessions.SessionRow, *, stopped: bool) -> EnvironmentSessionStopResponse:
    return EnvironmentSessionStopResponse(
        id=row.id,
        environment_id=row.environment_id,
        status=row.status,  # type: ignore[arg-type]
        ended_reason=row.ended_reason,
        ended_at=row.ended_at,
        stopped=stopped,
    )


async def stop_session(actor: Actor, session_id: UUID) -> EnvironmentSessionStopResponse:
    """End the session ``admin_stopped`` and delete its sandbox (module
    docstring). Raises ``NotFoundError`` (404) for an unknown id; a session
    that already ended is returned as it is, ``stopped=False``."""
    row = await sessions.get_session(session_id)
    if row is None:
        raise NotFoundError(_NOT_FOUND)
    if row.status == EnvironmentSessionStatus.ENDED:
        return _stop_response(row, stopped=False)
    ended = await sessions.end_session(session_id, EnvironmentSessionEndReason.ADMIN_STOPPED)
    if ended is None:
        # Ended by someone else between the read and the update.
        current = await sessions.get_session(session_id)
        if current is None:
            raise NotFoundError(_NOT_FOUND)
        return _stop_response(current, stopped=False)

    write_admin_action(
        admin_user_id=actor.id,
        action_type=AdminActionType.ENVIRONMENT_SESSION_STOPPED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={
            "session_id": str(ended.id),
            "environment_id": str(ended.environment_id),
            "user_id": str(ended.user_id),
            "owner_kind": "conversation" if ended.conversation_id is not None else "automation_run",
            "owner_id": str(
                ended.conversation_id
                if ended.conversation_id is not None
                else ended.automation_run_id
            ),
            "was_status": row.status,
        },
        tables_written=["environment_sessions"],
    )
    # After the commit, outside any session: the trace row and the sandbox
    # delete (best effort, bounded; never raises).
    await sessions.remove_sandboxes(
        [sessions.LiveSandbox(ended.id, ended.environment_id, ended.sandbox_id, ended.runner_id)],
        EnvironmentSessionEndReason.ADMIN_STOPPED,
    )
    return _stop_response(ended, stopped=True)
