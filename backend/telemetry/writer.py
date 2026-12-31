"""Telemetry façade — schedules fire-and-forget audit/trace writes.

the ORM row construction this module used to do directly (it
imported ``backend.db.models.governance`` and opened its own
``AsyncSessionLocal`` sessions) now lives in ``backend/services/audit.py`` as
``insert_audit_event``/``insert_trace_event``/``insert_admin_action``/
``insert_audit_tool_call_step``, imported below under their original private
names so every existing caller and test patch target
(``backend.telemetry.writer._insert_*``) is unaffected. This module now owns
only the telemetry FAÇADE: the four public ``write_*`` functions, the
``asyncio.create_task`` fire-and-forget scheduling, the per-request/per-turn
``ContextVar``s, and event sequencing — no ``sqlalchemy`` or
``backend.db.models``/``backend.db.session`` import at all (the
``backend.db.constants`` import below is enums, not database access, and is
not what the rule bans). See ``backend/services/audit.py``'s module
docstring for why the insert primitives open their own session rather than
using the ``backend.services._session`` seam.

every ``asyncio.create_task`` that schedules one
of the four inserts above is wrapped in ``_track``, which registers the task
in the module-level ``_pending_writes`` set (a done-callback discards it as
soon as it finishes). ``drain_pending_writes`` awaits everything still in
that set, up to ``AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS`` — called from the
process lifespan's shutdown (``backend/main.py``) and from the test suite's
session-teardown drain (``backend/tests/integration/conftest.py``), so a
session or the process never ends with a pending audit/trace write still
holding a DB connection. The ``cb(...)`` task in ``write_trace_event`` (the
optional live-stream callback) is deliberately NOT tracked here — it sends
over an already-open WebSocket, not a DB insert, and is not what this drain
exists to protect.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from backend.constants import AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    AuditStatus,
    AuditStepStatus,
    TraceEventType,
)
from backend.services.audit import insert_admin_action as _insert_admin_action
from backend.services.audit import insert_audit_event as _insert_audit_event
from backend.services.audit import insert_audit_tool_call_step as _insert_audit_tool_call_step
from backend.services.audit import insert_trace_event as _insert_trace_event

if TYPE_CHECKING:  # pragma: no cover - typing only
    from backend.services.usage_cost import UsageCost

logger = logging.getLogger(__name__)

# Structural drain registry. Every audit/trace
# insert scheduled below via `asyncio.create_task` is registered here so a
# session (tests) or the process (lifespan shutdown) can await every
# still-pending write instead of tearing down the DB connection out from
# under it — see `drain_pending_writes`. The done-callback discards the task
# as soon as it finishes, so this set only ever holds tasks genuinely still
# in flight; it never grows unbounded across the process's lifetime.
_pending_writes: set[asyncio.Task] = set()


def _track(task: asyncio.Task) -> asyncio.Task:
    """Register a fire-and-forget audit/trace write task for draining."""
    _pending_writes.add(task)
    task.add_done_callback(_pending_writes.discard)
    return task


async def drain_pending_writes(timeout: float = AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS) -> int:
    """Await every currently-pending audit/trace write task, up to ``timeout`` seconds.

    Returns the number of tasks that were pending when the drain started
    (regardless of whether every one of them finished within the timeout).
    Never raises: the underlying `_insert_*` primitives already catch and log
    their own exceptions (see `backend/services/audit.py`'s module docstring
    for why that swallow-and-log contract is deliberate), so nothing here
    calls `.result()`/re-raises on the awaited tasks. A timeout logs exactly
    one WARNING naming how many tasks were still pending — the caller (a
    test session's teardown, or the process lifespan's shutdown) proceeds
    either way, since a stuck audit write must never block shutdown forever.

    Only tasks bound to the CURRENT running loop are awaited — `asyncio.wait`
    raises if handed a task created on a different loop, which would
    otherwise be possible if something schedules a write from a foreign loop
    (e.g. a synchronous `TestClient` request runs the app, and any audit
    write it triggers, on its own internal loop/thread, not the caller's).
    Nothing in this codebase does that (verified: no sync test
    exercises a mutating endpoint through `TestClient`), so this is
    defensive rather than a live gap today.

    this is NOT a "some other drain call eventually
    gets it" situation: a task left behind here is only ever removed by
    ITS OWN done-callback (`_track`'s `task.add_done_callback`), which
    fires on ITS OWN loop when the task finishes normally. If that foreign
    loop is closed before the task runs to completion, the task never
    finishes, the callback never fires, and the task stays in
    `_pending_writes` for the remaining life of the process — a real,
    accepted leak in that scenario, not a deferred drain. Nothing calls
    `drain_pending_writes()` from any loop other than the one a write's own
    caller is running on, so there is no "that loop's own drain" waiting to
    reap it either. If a genuine cross-loop write source is ever added,
    this needs either its own explicit drain call on that loop before it
    closes, or per-loop tracking (a `dict[loop, set[Task]]` keyed by
    `Task.get_loop()`) so each loop can drain its own subset before exit.
    """
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        return 0
    pending = [t for t in _pending_writes if t.get_loop() is current_loop]
    if not pending:
        return 0
    _done, still_pending = await asyncio.wait(pending, timeout=timeout)
    if still_pending:
        logger.warning(
            "drain_pending_writes timed out after %.1fs with %d audit/trace "
            "write task(s) still pending",
            timeout,
            len(still_pending),
        )
    return len(pending)


# Per-request callback set by the chat WebSocket handler.
# Signature: async (event_type, sequence, actor, payload, ts) -> None
# (`ts` is the one instant the stored row also carries.)
_trace_stream_cb: ContextVar[
    Callable[[TraceEventType, int, str, dict | None, datetime], Coroutine] | None
] = ContextVar("_trace_stream_cb", default=None)

# Per-turn callback set by _process_turn for relay-capable sessions.
# Signature: async (server_name, tool, arguments, command, args, env) -> dict
# Sends a local_dispatch_request frame over the turn's own WebSocket and awaits
# the matching local_dispatch_result reply.  None when no relay is active (e.g.
# non-Electron sessions or turns not wired to a relay-capable connection).
# Raises McpCallError on timeout, disconnect, or ok:false reply from the client.
_local_dispatch_cb: ContextVar[
    Callable[[str, str, dict, str, list[str], dict | None], Awaitable[dict]] | None
] = ContextVar("_local_dispatch_cb", default=None)


def write_audit_event(
    user_id: UUID,
    user_role: str,
    status: AuditStatus,
    *,
    event_id: UUID | None = None,
    conversation_id: UUID | None = None,
    skill_group: str | None = None,
    skill_name: str | None = None,
    supervisor_model_id: UUID | None = None,
    subagent_model_id: UUID | None = None,
    token_usage: dict | None = None,
    mcp_server: str | None = None,
    mcp_server_id: UUID | None = None,
    mcp_tool: str | None = None,
    arguments: dict | None = None,
    response_summary: str | None = None,
    latency_ms: int | None = None,
    dispatch_via: str | None = None,
    automation_id: UUID | None = None,
    automation_instance_id: UUID | None = None,
    automation_trigger: str | None = None,
    usage_cost: "UsageCost | None" = None,
    continues_audit_event_id: UUID | None = None,
    answer_check_message_id: UUID | None = None,
    prompt_improvement: bool = False,
    error_code: str | None = None,
    error_phase: str | None = None,
    error_type: str | None = None,
) -> UUID:
    """Schedule an audit_tool_calls insert and return the pre-generated ID immediately.

     ``usage_cost`` is the turn's cost snapshot when the caller
     already computed it (the chat turn does, for its ``response`` frame): it is
     stored as given, in the same INSERT. When omitted and ``token_usage`` has
     calls, the insert prices them itself.

     ``continues_audit_event_id``: the first audit row of the answer
     a Continue turn continues; NULL for every other row.

     ``error_code`` / ``error_phase`` / ``error_type`` say how a failed
     turn failed: the code the ``turn_error`` trace row carries, where
     (``AuditErrorPhase``) and the exception's CLASS name - never its text. NULL on a
     row that did not fail with an error.

     ``supervisor_model_id`` / ``subagent_model_id`` are the models the turn
     actually called (the same source as the ``llm_step_models`` trace row, never the
     configured first choice): the routing model - only when the Supervisor made a
     routing call - and the model that wrote the answer, or on a failure the last
     one tried.

     ``automation_id`` links the audit row to the automation that triggered the turn.
    NULL for normal interactive turns.

     ``automation_instance_id`` additionally links the row to
     the specific enabled INSTANCE the call ran under — see
     ``audit_tool_calls.automation_instance_id``'s own column docstring. NULL
     whenever ``automation_id`` is NULL, same as ``automation_trigger``.

     ``automation_trigger`` ('scheduled' | 'manual') records how that run was
     started — NULL whenever ``automation_id`` is NULL.
    """
    pre_id = event_id if event_id is not None else uuid.uuid4()
    _track(
        asyncio.create_task(
            _insert_audit_event(
                event_id=pre_id,
                user_id=user_id,
                user_role=user_role,
                status=status,
                conversation_id=conversation_id,
                skill_group=skill_group,
                skill_name=skill_name,
                supervisor_model_id=supervisor_model_id,
                subagent_model_id=subagent_model_id,
                token_usage=token_usage,
                mcp_server=mcp_server,
                mcp_server_id=mcp_server_id,
                mcp_tool=mcp_tool,
                arguments=arguments,
                response_summary=response_summary,
                latency_ms=latency_ms,
                dispatch_via=dispatch_via,
                automation_id=automation_id,
                automation_instance_id=automation_instance_id,
                automation_trigger=automation_trigger,
                usage_cost=usage_cost,
                continues_audit_event_id=continues_audit_event_id,
                answer_check_message_id=answer_check_message_id,
                prompt_improvement=prompt_improvement,
                error_code=error_code,
                error_phase=error_phase,
                error_type=error_type,
            )
        )
    )
    return pre_id


def write_trace_event(
    audit_event_id: UUID,
    sequence: int,
    event_type: TraceEventType,
    actor: str,
    payload: dict | None = None,
) -> None:
    """Schedule an audit_trace_events insert, and stream the event if a callback is active.

    LLM_REQUEST_PAYLOAD events are stream-only — never written to audit_trace_events.
    """
    _write_trace(audit_event_id, sequence, event_type, actor, payload, payload)


def write_trace_event_streamed_as(
    audit_event_id: UUID,
    sequence: int,
    event_type: TraceEventType,
    actor: str,
    payload: dict,
    stream_payload: dict,
) -> None:
    """``write_trace_event`` for a row whose STREAMED copy differs from the
    stored one: the stream callback receives *stream_payload*,
    the persisted row keeps *payload* whole. ``llm_step_models`` streams its
    token ``usage`` only to a DEBUG turn while the audit row always keeps it."""
    _write_trace(audit_event_id, sequence, event_type, actor, payload, stream_payload)


def _write_trace(
    audit_event_id: UUID,
    sequence: int,
    event_type: TraceEventType,
    actor: str,
    payload: dict | None,
    stream_payload: dict | None,
) -> None:
    # One instant for the streamed frame and the stored row, so the
    # live tooltip and the reloaded one name the same moment.
    ts = datetime.now(UTC)
    cb = _trace_stream_cb.get()
    if cb is not None:
        asyncio.create_task(cb(event_type, sequence, actor, stream_payload, ts))

    if event_type in (TraceEventType.LLM_REQUEST_PAYLOAD, TraceEventType.LLM_RESPONSE_PAYLOAD):
        return  # stream-only — never persist

    _track(
        asyncio.create_task(
            _insert_trace_event(
                audit_event_id=audit_event_id,
                sequence=sequence,
                event_type=event_type,
                actor=actor,
                payload=payload,
                timestamp=ts,
            )
        )
    )


def write_admin_action(
    admin_user_id: UUID | None,
    action_type: AdminActionType,
    status: AdminActionStatus,
    *,
    prompt: str | None = None,
    draft_payload: dict | None = None,
    confirmed_payload: dict | None = None,
    agent_actions: list[dict] | None = None,
    tables_written: list[str] | None = None,
    agent_trace_id: UUID | None = None,
) -> UUID:
    """Schedule an audit_admin_actions insert and return the pre-generated ID immediately."""
    action_id = uuid.uuid4()
    _track(
        asyncio.create_task(
            _insert_admin_action(
                action_id=action_id,
                admin_user_id=admin_user_id,
                action_type=action_type,
                status=status,
                prompt=prompt,
                draft_payload=draft_payload,
                confirmed_payload=confirmed_payload,
                agent_actions=agent_actions,
                tables_written=tables_written,
                agent_trace_id=agent_trace_id,
            )
        )
    )
    return action_id


def write_audit_tool_call_step(
    audit_tool_call_id: UUID,
    position: int,
    skill_name: str | None,
    skill_group: str,
    mcp_server: str,
    mcp_tool: str,
    status: AuditStepStatus,
    response_summary: str,
    latency_ms: int,
    *,
    arguments: dict | None = None,
    dispatch_via: str | None = None,
    mcp_server_id: UUID | None = None,
    environment_session_id: UUID | None = None,
) -> UUID:
    """Schedule an audit_tool_call_steps insert; return the pre-generated ID immediately.

    Fire-and-forget, like ``write_trace_event`` — it must never be awaited by
    the tool loop and never block or fail a turn. ``audit_tool_call_id`` is a
    **soft link**: the parent ``audit_tool_calls`` row is written only in the
    turn's ``finally`` block, i.e. *after* these step rows, so there is no DB FK
    to violate (see migration 0059's docstring and the precedent in 0005). An
    orphan step row beats a missing one — a turn that crashes mid-loop must
    still leave a record of the tool calls that actually executed.

    Nothing calls this yet (schema + writer only). The
    multi-step Subagent loop will call it once per tool call, including
    per-call RBAC/autonomy-ceiling denials, which must still produce a step row.
    """
    step_id = uuid.uuid4()
    _track(
        asyncio.create_task(
            _insert_audit_tool_call_step(
                step_id=step_id,
                audit_tool_call_id=audit_tool_call_id,
                position=position,
                skill_name=skill_name,
                skill_group=skill_group,
                mcp_server=mcp_server,
                mcp_server_id=mcp_server_id,
                mcp_tool=mcp_tool,
                status=status,
                response_summary=response_summary,
                latency_ms=latency_ms,
                arguments=arguments,
                dispatch_via=dispatch_via,
                environment_session_id=environment_session_id,
            )
        )
    )
    return step_id


def track_background_write(task: asyncio.Task) -> asyncio.Task:
    """Register another fire-and-forget task that reads or writes the database (a push
    notification's send) so shutdown and every test's teardown await it like an audit write,
    instead of cancelling it inside a transaction."""
    return _track(task)
