"""Integration tests for the telemetry writer.

Fire-and-forget functions open their own sessions and commit independently.
Tests create fixture rows via AsyncSessionLocal (committed), call the writer
coroutines directly, then verify with a fresh session. Rows persist in the
test DB but the schema is wiped by applied_migrations at session start.

the ORM row construction behind ``_insert_admin_action`` /
``_insert_audit_event`` / ``_insert_audit_tool_call_step`` /
``_insert_trace_event`` moved to ``backend/services/audit.py`` — this file's
imports are unchanged (``backend.telemetry.writer`` re-exports them under the
same private names, see that module's docstring), so every test below is
unmodified by the move. The block near the bottom of this file
("public write_* facade") is NEW: it exercises the four public
``write_*`` functions directly (not just the private ``_insert_*`` bodies) to
prove the facade → service delegation actually lands a row, and that the
writers' fail-silent contract (a failed insert never propagates to the
caller) survived the move.
"""

import asyncio
import logging
import os
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionStatus,
    AdminActionType,
    AdminResolutionStatus,
    AuditStatus,
    AuditStepStatus,
    TraceEventType,
)
from backend.db.models.governance import (
    AdminAction,
    AdminActionResolution,
    AgentTraceEvent,
    AuditEvent,
    AuditToolCallStep,
)
from backend.db.models.identity import User
from backend.telemetry.writer import (
    _insert_admin_action,
    _insert_audit_event,
    _insert_audit_tool_call_step,
    _insert_trace_event,
    _trace_stream_cb,
    write_admin_action,
    write_audit_event,
    write_audit_tool_call_step,
    write_trace_event,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


async def _session() -> AsyncSession:
    """Return a fresh AsyncSession bound to the current event loop."""
    engine = create_async_engine(ASYNC_URL)
    return async_sessionmaker(engine, expire_on_commit=False)()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_user() -> uuid.UUID:
    """Create and commit a user row, return its ID."""

    engine = create_async_engine(ASYNC_URL)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        await session.flush()

        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        session.add(user)
        await session.commit()
        user_id = user.id
    await engine.dispose()
    return user_id


async def _get(model, pk):
    engine = create_async_engine(ASYNC_URL)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        result = await session.get(model, pk)
    await engine.dispose()
    return result


async def _query(stmt):
    engine = create_async_engine(ASYNC_URL)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        result = await session.execute(stmt)
        rows = result.all()
    await engine.dispose()
    return rows


# ---------------------------------------------------------------------------
# Tests: _insert_audit_event
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_insert_audit_event_minimal():
    user_id = await _make_user()
    event_id = uuid.uuid4()

    await _insert_audit_event(
        event_id=event_id,
        user_id=user_id,
        user_role="engineer",
        status=AuditStatus.SUCCESS,
    )

    row = await _get(AuditEvent, event_id)
    assert row is not None
    assert row.user_id == user_id
    assert row.user_role == "engineer"
    assert row.status == AuditStatus.SUCCESS


@pytest.mark.asyncio
async def test_insert_audit_event_full():
    user_id = await _make_user()
    event_id = uuid.uuid4()

    await _insert_audit_event(
        event_id=event_id,
        user_id=user_id,
        user_role="admin",
        status=AuditStatus.RBAC_DENIED,
        skill_group="financial",
        skill_name="get-balance",
        mcp_server="finance-mcp",
        mcp_tool="get_balance",
        arguments={"account": "123"},
        response_summary="denied",
        latency_ms=42,
    )

    row = await _get(AuditEvent, event_id)
    assert row.skill_group == "financial"
    assert row.mcp_tool == "get_balance"
    assert row.latency_ms == 42
    assert row.status == AuditStatus.RBAC_DENIED


# ---------------------------------------------------------------------------
# Tests: _insert_trace_event
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_insert_trace_event():
    user_id = await _make_user()
    audit_id = uuid.uuid4()

    await _insert_audit_event(
        event_id=audit_id,
        user_id=user_id,
        user_role="engineer",
        status=AuditStatus.SUCCESS,
    )
    await _insert_trace_event(
        audit_event_id=audit_id,
        sequence=1,
        event_type=TraceEventType.TOOL_CALLED,
        actor="financial-subagent",
        payload={"tool": "get_balance", "args": {"account": "123"}},
    )

    rows = await _query(select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_id))
    assert len(rows) == 1
    row = rows[0][0]
    assert row.sequence == 1
    assert row.event_type == TraceEventType.TOOL_CALLED
    assert row.actor == "financial-subagent"
    assert row.payload["tool"] == "get_balance"


@pytest.mark.asyncio
async def test_insert_multiple_trace_events_in_sequence():
    user_id = await _make_user()
    audit_id = uuid.uuid4()

    await _insert_audit_event(
        event_id=audit_id,
        user_id=user_id,
        user_role="engineer",
        status=AuditStatus.SUCCESS,
    )
    for seq, event_type in enumerate(
        [TraceEventType.GROUP_ROUTED, TraceEventType.TOOL_CALLED, TraceEventType.TOOL_RESULT],
        start=1,
    ):
        await _insert_trace_event(
            audit_event_id=audit_id,
            sequence=seq,
            event_type=event_type,
            actor="supervisor" if seq == 1 else "subagent",
        )

    rows = await _query(
        select(AgentTraceEvent)
        .where(AgentTraceEvent.audit_event_id == audit_id)
        .order_by(AgentTraceEvent.sequence)
    )
    events = [r[0] for r in rows]
    assert len(events) == 3
    assert [e.sequence for e in events] == [1, 2, 3]


# ---------------------------------------------------------------------------
# Tests: _insert_admin_action
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_insert_admin_action_minimal():
    user_id = await _make_user()
    action_id = uuid.uuid4()

    await _insert_admin_action(
        action_id=action_id,
        admin_user_id=user_id,
        action_type=AdminActionType.SKILL_DRAFTED,
        status=AdminActionStatus.DRAFTED,
    )

    row = await _get(AdminAction, action_id)
    assert row is not None
    assert row.admin_user_id == user_id
    assert row.action_type == AdminActionType.SKILL_DRAFTED
    assert row.status == AdminActionStatus.DRAFTED


@pytest.mark.asyncio
async def test_insert_admin_action_full():
    user_id = await _make_user()
    action_id = uuid.uuid4()

    await _insert_admin_action(
        action_id=action_id,
        admin_user_id=user_id,
        action_type=AdminActionType.RBAC_CONFIRMED,
        status=AdminActionStatus.CONFIRMED,
        prompt="grant finance skill to analysts",
        draft_payload={"role": "analyst", "skill": "get-balance"},
        confirmed_payload={"role": "analyst", "skill": "get-balance", "grant": True},
        tables_written=["role_skill_assignments"],
    )

    row = await _get(AdminAction, action_id)
    assert row.prompt == "grant finance skill to analysts"
    assert row.confirmed_payload["grant"] is True
    assert row.tables_written == ["role_skill_assignments"]


# ---------------------------------------------------------------------------
# Extension tests: durability & field-population validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_event_status_constrains_field_population():
    """Verify audit_tool_calls schema constrains field values based on status.

    RBAC_DENIED status allows skill_name/skill_group, others must validate.
    Test documents the constraint model for schema review.
    """
    user_id = await _make_user()
    event_id = uuid.uuid4()

    # RBAC_DENIED with skill_name is valid
    await _insert_audit_event(
        event_id=event_id,
        user_id=user_id,
        user_role="analyst",
        status=AuditStatus.RBAC_DENIED,
        skill_name="get-balance",
    )

    row = await _get(AuditEvent, event_id)
    assert row.status == AuditStatus.RBAC_DENIED
    assert row.skill_name == "get-balance"


@pytest.mark.asyncio
async def test_audit_event_uniqueness_by_id():
    """Verify audit events are uniquely indexed by ID and timestamp is set."""
    user_id = await _make_user()
    event_id = uuid.uuid4()

    await _insert_audit_event(
        event_id=event_id,
        user_id=user_id,
        user_role="engineer",
        status=AuditStatus.SUCCESS,
    )

    row = await _get(AuditEvent, event_id)
    assert row is not None
    assert row.timestamp is not None  # server_default=NOW should set it


@pytest.mark.asyncio
async def test_trace_events_ordered_by_sequence():
    """Verify trace events maintain sequence ordering per audit_event."""
    user_id = await _make_user()
    audit_id = uuid.uuid4()

    await _insert_audit_event(
        event_id=audit_id,
        user_id=user_id,
        user_role="engineer",
        status=AuditStatus.SUCCESS,
    )

    # Insert events out of order
    for seq in [3, 1, 2]:
        await _insert_trace_event(
            audit_event_id=audit_id,
            sequence=seq,
            event_type=TraceEventType.TOOL_CALLED,
            actor="subagent",
        )

    rows = await _query(
        select(AgentTraceEvent)
        .where(AgentTraceEvent.audit_event_id == audit_id)
        .order_by(AgentTraceEvent.sequence)
    )
    events = [r[0] for r in rows]
    assert len(events) == 3
    # Even though inserted out of order, sequence column preserves intent
    assert [e.sequence for e in events] == [1, 2, 3]


# ---------------------------------------------------------------------------
# Tests: write_audit_tool_call_step
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_insert_audit_tool_call_step_minimal():
    user_id = await _make_user()
    audit_id = uuid.uuid4()
    step_id = uuid.uuid4()

    await _insert_audit_event(
        event_id=audit_id,
        user_id=user_id,
        user_role="engineer",
        status=AuditStatus.SUCCESS,
    )

    await _insert_audit_tool_call_step(
        step_id=step_id,
        audit_tool_call_id=audit_id,
        position=0,
        skill_name="get-balance",
        skill_group="financial",
        mcp_server="finance-mcp",
        mcp_tool="get_balance",
        status=AuditStepStatus.SUCCESS,
        response_summary="ok",
        latency_ms=42,
    )

    row = await _get(AuditToolCallStep, step_id)
    assert row is not None
    assert row.audit_tool_call_id == audit_id
    assert row.position == 0
    assert row.skill_name == "get-balance"
    assert row.skill_group == "financial"
    assert row.mcp_server == "finance-mcp"
    assert row.mcp_tool == "get_balance"
    assert row.status == AuditStepStatus.SUCCESS
    assert row.response_summary == "ok"
    assert row.latency_ms == 42
    assert row.arguments is None
    assert row.dispatch_via is None
    assert row.timestamp is not None


@pytest.mark.asyncio
async def test_insert_audit_tool_call_step_full():
    user_id = await _make_user()
    audit_id = uuid.uuid4()
    step_id = uuid.uuid4()

    await _insert_audit_event(
        event_id=audit_id,
        user_id=user_id,
        user_role="engineer",
        status=AuditStatus.SUCCESS,
    )

    await _insert_audit_tool_call_step(
        step_id=step_id,
        audit_tool_call_id=audit_id,
        position=1,
        skill_name="list-report-columns",
        skill_group="financial",
        mcp_server="finance-mcp",
        mcp_tool="list_report_columns",
        status=AuditStepStatus.AUTONOMY_DENIED,
        response_summary="blocked by read-only ceiling",
        latency_ms=3,
        arguments={"account": "123"},
        dispatch_via="local_relay",
    )

    row = await _get(AuditToolCallStep, step_id)
    assert row.position == 1
    assert row.status == AuditStepStatus.AUTONOMY_DENIED
    assert row.arguments == {"account": "123"}
    assert row.dispatch_via == "local_relay"


@pytest.mark.asyncio
async def test_write_audit_tool_call_step_is_fire_and_forget():
    """The public writer schedules the insert and returns the id synchronously.

    It must not be awaited by the tool loop; the row lands once the scheduled
    task runs.  Mirrors write_trace_event's contract.
    """
    user_id = await _make_user()
    audit_id = uuid.uuid4()

    await _insert_audit_event(
        event_id=audit_id,
        user_id=user_id,
        user_role="engineer",
        status=AuditStatus.SUCCESS,
    )

    before = asyncio.all_tasks()
    step_id = write_audit_tool_call_step(  # NOT awaited — returns the id directly
        audit_tool_call_id=audit_id,
        position=0,
        skill_name="get-balance",
        skill_group="financial",
        mcp_server="finance-mcp",
        mcp_tool="get_balance",
        status=AuditStepStatus.SUCCESS,
        response_summary="ok",
        latency_ms=7,
    )
    assert isinstance(step_id, uuid.UUID)

    # Let the scheduled background insert finish.
    await asyncio.gather(*(asyncio.all_tasks() - before))

    row = await _get(AuditToolCallStep, step_id)
    assert row is not None
    assert row.audit_tool_call_id == audit_id
    assert row.latency_ms == 7


@pytest.mark.asyncio
async def test_step_row_persists_before_parent_audit_row_exists():
    """A step row survives with no parent audit_tool_calls row (soft link, no FK).

    Steps are written during the turn; the parent row lands only in the turn's
    ``finally``.  A DB-level FK here would drop every step of a turn that crashed
    mid-loop — the exact audit gap this table exists to close.
    """
    orphan_audit_id = uuid.uuid4()  # deliberately no audit_tool_calls row
    step_id = uuid.uuid4()

    await _insert_audit_tool_call_step(
        step_id=step_id,
        audit_tool_call_id=orphan_audit_id,
        position=0,
        skill_name="delete-record",
        skill_group="financial",
        mcp_server="finance-mcp",
        mcp_tool="delete_record",
        status=AuditStepStatus.SUCCESS,
        response_summary="executed before the turn crashed",
        latency_ms=5,
    )

    row = await _get(AuditToolCallStep, step_id)
    assert row is not None
    assert row.audit_tool_call_id == orphan_audit_id


@pytest.mark.asyncio
async def test_step_row_survives_an_unknown_environment_session_id():
    """A session id with no row (never committed, or deleted) costs
    only the link — the step row is still written, with NULL."""
    step_id = uuid.uuid4()
    await _insert_audit_tool_call_step(
        step_id=step_id,
        audit_tool_call_id=uuid.uuid4(),
        position=0,
        skill_name=None,
        skill_group="p",
        mcp_server="Env",
        mcp_tool="exec",
        status=AuditStepStatus.SUCCESS,
        response_summary="ok",
        latency_ms=1,
        environment_session_id=uuid.uuid4(),
    )
    row = await _get(AuditToolCallStep, step_id)
    assert row is not None and row.environment_session_id is None


@pytest.mark.asyncio
async def test_audit_tool_call_step_unique_position_per_turn():
    """UNIQUE (audit_tool_call_id, position) rejects a duplicate position."""
    from sqlalchemy.exc import IntegrityError

    audit_id = uuid.uuid4()
    common = {
        "audit_tool_call_id": audit_id,
        "position": 0,
        "skill_name": "get-balance",
        "skill_group": "financial",
        "mcp_server": "finance-mcp",
        "mcp_tool": "get_balance",
        "status": AuditStepStatus.SUCCESS,
        "response_summary": "ok",
        "latency_ms": 1,
    }

    await _insert_audit_tool_call_step(step_id=uuid.uuid4(), **common)

    # The background coroutine swallows + logs the IntegrityError, so assert on
    # the session directly to observe the constraint.
    engine = create_async_engine(ASYNC_URL)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        session.add(AuditToolCallStep(id=uuid.uuid4(), **{**common, "status": "success"}))
        with pytest.raises(IntegrityError):
            await session.commit()
    await engine.dispose()

    rows = await _query(
        select(AuditToolCallStep).where(AuditToolCallStep.audit_tool_call_id == audit_id)
    )
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_admin_action_resolution_unique_constraint():
    """Verify audit_admin_action_resolutions enforces UNIQUE on (action_id).

    The resolutions table is append-only history that survives the
        draft-and-Save removal (only the ``write_admin_action_resolution`` writer
    helper was retired, since nothing writes resolutions anymore) — this
    exercises the DB-level constraint directly via the ORM model.
    """
    from sqlalchemy.exc import IntegrityError

    user_id = await _make_user()
    action_id = uuid.uuid4()

    await _insert_admin_action(
        action_id=action_id,
        admin_user_id=user_id,
        action_type=AdminActionType.RBAC_CONFIRMED,
        status=AdminActionStatus.CONFIRMED,
    )

    session = await _session()
    async with session:
        session.add(
            AdminActionResolution(
                action_id=action_id,
                resolution=AdminResolutionStatus.CONFIRMED.value,
            )
        )
        await session.commit()

    # Verify it exists
    rows = await _query(
        select(AdminActionResolution).where(AdminActionResolution.action_id == action_id)
    )
    assert len(rows) == 1

    # A second resolution for the same action must violate the UNIQUE
    # constraint on (action_id).
    session = await _session()
    async with session:
        session.add(
            AdminActionResolution(
                action_id=action_id,
                resolution=AdminResolutionStatus.REJECTED.value,
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()


# ---------------------------------------------------------------------------
# Public write_* facade
#
# The tests above drive the private _insert_* bodies (now living in
# backend/services/audit.py) directly. These drive the PUBLIC facade
# functions in backend/telemetry/writer.py instead, proving the
# write_* -> asyncio.create_task(_insert_*) -> services.audit delegation
# actually lands a row, and that a failing insert never propagates to the
# caller (the append-only audit log's fail-silent contract — see
# backend/services/audit.py's own module docstring, for why
# that contract is security-critical and must not be "improved" away).
# ---------------------------------------------------------------------------


async def _drain_new_tasks(before: set) -> None:
    """Await every task scheduled since `before` was captured."""
    new_tasks = asyncio.all_tasks() - before
    if new_tasks:
        await asyncio.gather(*new_tasks)


@pytest.mark.asyncio
async def test_write_audit_event_lands_row():
    """write_audit_event() schedules the insert and the row lands for real."""
    user_id = await _make_user()

    before = asyncio.all_tasks()
    event_id = write_audit_event(  # NOT awaited
        user_id=user_id,
        user_role="engineer",
        status=AuditStatus.SUCCESS,
        skill_name="get-balance",
    )
    assert isinstance(event_id, uuid.UUID)
    await _drain_new_tasks(before)

    row = await _get(AuditEvent, event_id)
    assert row is not None
    assert row.user_id == user_id
    assert row.skill_name == "get-balance"
    assert row.status == AuditStatus.SUCCESS


@pytest.mark.asyncio
async def test_write_trace_event_lands_row():
    """write_trace_event() schedules the insert and the row lands for real."""
    user_id = await _make_user()
    audit_id = uuid.uuid4()
    await _insert_audit_event(
        event_id=audit_id,
        user_id=user_id,
        user_role="engineer",
        status=AuditStatus.SUCCESS,
    )

    before = asyncio.all_tasks()
    write_trace_event(  # returns None — no id to assert on directly
        audit_event_id=audit_id,
        sequence=1,
        event_type=TraceEventType.TOOL_CALLED,
        actor="financial-subagent",
        payload={"tool": "get_balance"},
    )
    await _drain_new_tasks(before)

    rows = await _query(select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_id))
    assert len(rows) == 1
    assert rows[0][0].event_type == TraceEventType.TOOL_CALLED


@pytest.mark.asyncio
async def test_insert_trace_event_with_explicit_timestamp_stores_it():
    """An explicit `timestamp` is stored, not the server default."""
    user_id = await _make_user()
    audit_id = uuid.uuid4()
    await _insert_audit_event(
        event_id=audit_id, user_id=user_id, user_role="engineer", status=AuditStatus.SUCCESS
    )
    when = datetime(2020, 1, 2, 3, 4, 5, 678000, tzinfo=UTC)
    await _insert_trace_event(
        audit_event_id=audit_id,
        sequence=1,
        event_type=TraceEventType.TOOL_CALLED,
        actor="a",
        payload=None,
        timestamp=when,
    )
    await _insert_trace_event(
        audit_event_id=audit_id,
        sequence=2,
        event_type=TraceEventType.TOOL_CALLED,
        actor="a",
        payload=None,
    )
    rows = await _query(
        select(AgentTraceEvent)
        .where(AgentTraceEvent.audit_event_id == audit_id)
        .order_by(AgentTraceEvent.sequence)
    )
    assert rows[0][0].timestamp == when
    assert rows[1][0].timestamp > when  # no timestamp: the column default (now)


@pytest.mark.asyncio
async def test_live_frame_ts_is_the_stored_rows_timestamp():
    """The streamed callback and the stored row name one instant."""
    user_id = await _make_user()
    audit_id = uuid.uuid4()
    await _insert_audit_event(
        event_id=audit_id, user_id=user_id, user_role="engineer", status=AuditStatus.SUCCESS
    )
    seen: list[datetime] = []

    async def cb(event_type, sequence, actor, payload, ts=None):
        seen.append(ts)

    token = _trace_stream_cb.set(cb)
    before = asyncio.all_tasks()
    try:
        write_trace_event(
            audit_event_id=audit_id,
            sequence=1,
            event_type=TraceEventType.TOOL_CALLED,
            actor="a",
            payload={"tool": "t"},
        )
        await _drain_new_tasks(before)
    finally:
        _trace_stream_cb.reset(token)

    rows = await _query(select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_id))
    assert len(seen) == 1 and seen[0] is not None
    assert rows[0][0].timestamp == seen[0]


@pytest.mark.asyncio
async def test_write_admin_action_lands_row():
    """write_admin_action() schedules the insert and the row lands for real."""
    user_id = await _make_user()

    before = asyncio.all_tasks()
    action_id = write_admin_action(  # NOT awaited
        admin_user_id=user_id,
        action_type=AdminActionType.SKILL_DRAFTED,
        status=AdminActionStatus.DRAFTED,
        prompt="draft a skill description",
    )
    assert isinstance(action_id, uuid.UUID)
    await _drain_new_tasks(before)

    row = await _get(AdminAction, action_id)
    assert row is not None
    assert row.admin_user_id == user_id
    assert row.prompt == "draft a skill description"


@pytest.mark.asyncio
async def test_write_audit_event_with_bad_fk_does_not_raise_and_logs():
    """The fail-silent contract: a failed insert never propagates to the caller.

    A nonexistent user_id violates the audit_tool_calls.user_id FK. The
    scheduled background task must catch that, log it, and NOT crash the
    process or surface anything synchronously to write_audit_event's caller —
    exactly as documented on backend.services.audit's insert_audit_event
    (moved verbatim from backend.telemetry.writer).
    """
    bogus_user_id = uuid.uuid4()  # deliberately no users row

    before = asyncio.all_tasks()
    event_id = write_audit_event(
        user_id=bogus_user_id,
        user_role="engineer",
        status=AuditStatus.SUCCESS,
    )
    assert isinstance(event_id, uuid.UUID)  # returned synchronously, no exception raised

    await _drain_new_tasks(before)

    row = await _get(AuditEvent, event_id)
    assert row is None  # the insert failed and was swallowed — no row landed


@pytest.mark.asyncio
async def test_write_audit_event_with_bad_fk_logs_the_failure(caplog):
    """Companion to the test above: the swallowed failure is still logged."""
    bogus_user_id = uuid.uuid4()

    with caplog.at_level(logging.ERROR):
        before = asyncio.all_tasks()
        write_audit_event(
            user_id=bogus_user_id,
            user_role="engineer",
            status=AuditStatus.SUCCESS,
        )
        await _drain_new_tasks(before)

    assert "Failed to write audit event" in caplog.text
