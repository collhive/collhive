"""Integration tests for the audit SERVICE layer.

Proves the extraction in ``backend/services/audit.py`` is directly callable
and HTTP-agnostic. Mirrors ``test_skills_service.py``'s
structure/fixture patterns.

  1. list_audit_events() returns rows newest-first WITH the display-name
     outerjoin resolved (user_email / user_display_name populated), honouring
     ``limit``.
  2. get_audit_event() returns the row (email fields default to None — same
     shape the pre-refactor route produced); unknown id raises NotFoundError
     (a plain domain exception) — NOT fastapi.HTTPException.
  3. list_trace_events() returns the turn's trace rows ordered by sequence.
  4. list_admin_actions() resolves the acting admin's display name and
     attaches the action's resolution row when one exists; get_admin_action()
     ditto for a single row, NotFoundError on unknown id.
  5. list_oauth_events() honours the event_type filter.
  6. query_audit_stats() — direct service-level calls: a basic count, a
     'time'-dimension filter raising ValidationError(status_code=400), and a
     >90-day span raising ValidationError(status_code=400). (The exhaustive
     allowlist/aggregation matrix stays in test_audit_stats.py, which drives
     the HTTP surface and stays green unchanged — proving the REST handler is
     a thin wrapper over this layer.)

Everything here is read-only over append-only tables: the tests write fixture
rows directly (tests are exempt from the import rule) and the service is only
ever asked to READ.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionStatus,
    AdminActionType,
    AdminResolutionStatus,
    AuditStatus,
    OauthEventType,
    TraceEventType,
)
from backend.db.models.configuration import McpServer
from backend.db.models.governance import (
    AdminAction,
    AdminActionResolution,
    AgentTraceEvent,
    AuditEvent,
    AuditOauthEvent,
)
from backend.db.models.identity import User
from backend.schemas.audit_stats import (
    StatDimension,
    StatFilterOp,
    StatMetric,
    StatsFilter,
    StatsQuery,
    TimeRange,
)
from backend.services.audit import (
    get_admin_action,
    get_audit_event,
    list_admin_actions,
    list_audit_events,
    list_oauth_events,
    list_trace_events,
    query_audit_stats,
)
from backend.services.errors import NotFoundError, ValidationError
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Per-test transactional DB session (rolled back after each test)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_user(db: AsyncSession, *, display_name: str = "Audit Test User") -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"user-{uid}@test.local",
        display_name=display_name,
        sso_subject=f"sub-{uid}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_audit_event(
    db: AsyncSession,
    user: User,
    *,
    timestamp: datetime | None = None,
    status: str = AuditStatus.SUCCESS,
) -> AuditEvent:
    event = AuditEvent(
        user_id=user.id,
        user_role="employee",
        status=status,
        **({"timestamp": timestamp} if timestamp is not None else {}),
    )
    db.add(event)
    await db.flush()
    return event


# ---------------------------------------------------------------------------
# 1. list_audit_events — ordering, limit, display-name resolution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_audit_events_resolves_names_orders_desc_and_limits(db):
    user = await _make_user(db, display_name="Eve Employee")
    base = datetime.now(UTC)
    old = await _make_audit_event(db, user, timestamp=base - timedelta(hours=2))
    mid = await _make_audit_event(db, user, timestamp=base - timedelta(hours=1))
    new = await _make_audit_event(db, user, timestamp=base)

    events = (await list_audit_events(limit=100)).items
    ids = [e.id for e in events]
    assert ids[:3] == [new.id, mid.id, old.id], "newest first"

    first = events[0]
    assert first.user_email == user.email
    assert first.user_display_name == "Eve Employee"
    assert first.status == AuditStatus.SUCCESS

    limited = (await list_audit_events(limit=2)).items
    assert [e.id for e in limited] == [new.id, mid.id]


# ---------------------------------------------------------------------------
# 2. get_audit_event — found + NotFoundError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_audit_event_and_not_found(db):
    user = await _make_user(db)
    event = await _make_audit_event(db, user)

    got = await get_audit_event(event.id)
    assert got.id == event.id
    assert got.user_id == user.id
    # The single-row read never did the display-name join — same shape kept.
    assert got.user_email is None
    assert got.user_display_name is None

    with pytest.raises(NotFoundError):
        await get_audit_event(uuid.uuid4())


# ---------------------------------------------------------------------------
# 3. list_trace_events — sequence order
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_trace_events_ordered_by_sequence(db):
    user = await _make_user(db)
    event = await _make_audit_event(db, user)
    for seq in (2, 0, 1):
        db.add(
            AgentTraceEvent(
                audit_event_id=event.id,
                sequence=seq,
                event_type=TraceEventType.TOOL_RESULT,
                actor="subagent",
                payload={"seq": seq},
            )
        )
    await db.flush()

    rows = await list_trace_events(event.id)
    assert [r.sequence for r in rows] == [0, 1, 2]
    assert all(r.audit_event_id == event.id for r in rows)

    assert await list_trace_events(uuid.uuid4()) == []


# ---------------------------------------------------------------------------
# 4. admin actions — display names + resolution attachment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_actions_listing_get_and_resolution(db):
    admin = await _make_user(db, display_name="Ada Admin")

    resolved = AdminAction(
        admin_user_id=admin.id,
        action_type=AdminActionType.SKILL_CONFIRMED,
        status=AdminActionStatus.CONFIRMED,
        timestamp=datetime.now(UTC),
    )
    unresolved = AdminAction(
        admin_user_id=admin.id,
        action_type=AdminActionType.SKILL_DRAFTED,
        status=AdminActionStatus.DRAFTED,
        timestamp=datetime.now(UTC) - timedelta(minutes=5),
    )
    db.add_all([resolved, unresolved])
    await db.flush()
    resolution = AdminActionResolution(
        action_id=resolved.id,
        resolution=AdminResolutionStatus.CONFIRMED,
        tables_written=["skills"],
    )
    db.add(resolution)
    await db.flush()

    actions = await list_admin_actions(limit=100)
    by_id = {a.id: a for a in actions}
    assert by_id[resolved.id].admin_user_email == admin.email
    assert by_id[resolved.id].admin_user_display_name == "Ada Admin"
    assert by_id[resolved.id].resolution is not None
    assert by_id[resolved.id].resolution.resolution == AdminResolutionStatus.CONFIRMED
    assert by_id[resolved.id].resolution.tables_written == ["skills"]
    assert by_id[unresolved.id].resolution is None
    # Newest first.
    assert actions.index(by_id[resolved.id]) < actions.index(by_id[unresolved.id])

    got = await get_admin_action(resolved.id)
    assert got.resolution is not None and got.resolution.action_id == resolved.id

    got_unresolved = await get_admin_action(unresolved.id)
    assert got_unresolved.resolution is None

    with pytest.raises(NotFoundError):
        await get_admin_action(uuid.uuid4())


# ---------------------------------------------------------------------------
# 5. list_oauth_events — event_type filter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_oauth_events_filters_by_event_type(db):
    user = await _make_user(db, display_name="Olive OAuth")
    server = McpServer(
        display_name=f"Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com",
    )
    db.add(server)
    await db.flush()

    consent = AuditOauthEvent(
        user_id=user.id,
        mcp_server_id=server.id,
        mcp_server_name=server.display_name,
        event_type=OauthEventType.CONSENT_INITIAL,
    )
    declined = AuditOauthEvent(
        user_id=user.id,
        mcp_server_id=server.id,
        mcp_server_name=server.display_name,
        event_type=OauthEventType.CONSENT_DECLINED,
    )
    db.add_all([consent, declined])
    await db.flush()

    all_events = await list_oauth_events(limit=100)
    ids = {e.id for e in all_events}
    assert {consent.id, declined.id} <= ids
    assert all_events[0].user_email == user.email
    assert all_events[0].user_display_name == "Olive OAuth"

    only_declined = await list_oauth_events(
        event_type=OauthEventType.CONSENT_DECLINED.value, limit=100
    )
    assert [e.id for e in only_declined] == [declined.id]


# ---------------------------------------------------------------------------
# 6. query_audit_stats — direct call + domain errors (not HTTPException)
# ---------------------------------------------------------------------------


def _last_day_range() -> TimeRange:
    now = datetime.now(UTC)
    return TimeRange(start=now - timedelta(days=1), end=now + timedelta(minutes=1))


@pytest.mark.asyncio
async def test_query_audit_stats_basic_count(db):
    user = await _make_user(db)
    for _ in range(3):
        await _make_audit_event(db, user)

    result = await query_audit_stats(
        StatsQuery(metric=StatMetric.COUNT, time_range=_last_day_range())
    )
    assert result.columns == ["count"]
    assert result.rows == [[3]]


@pytest.mark.asyncio
async def test_query_audit_stats_status_filter_bound(db):
    user = await _make_user(db)
    await _make_audit_event(db, user, status=AuditStatus.SUCCESS)
    await _make_audit_event(db, user, status=AuditStatus.ERROR)

    result = await query_audit_stats(
        StatsQuery(
            metric=StatMetric.COUNT,
            filters=[
                StatsFilter(
                    field=StatDimension.STATUS,
                    op=StatFilterOp.EQ,
                    value=AuditStatus.ERROR.value,
                )
            ],
            time_range=_last_day_range(),
        )
    )
    assert result.rows == [[1]]


@pytest.mark.asyncio
async def test_query_audit_stats_time_filter_raises_domain_error():
    with pytest.raises(ValidationError) as excinfo:
        await query_audit_stats(
            StatsQuery(
                metric=StatMetric.COUNT,
                filters=[
                    StatsFilter(field=StatDimension.TIME, op=StatFilterOp.EQ, value="2026-01-01")
                ],
                time_range=_last_day_range(),
            )
        )
    assert excinfo.value.status_code == 400
    assert "use time_range instead" in str(excinfo.value)


@pytest.mark.asyncio
async def test_query_audit_stats_span_cap_raises_domain_error():
    now = datetime.now(UTC)
    with pytest.raises(ValidationError) as excinfo:
        await query_audit_stats(
            StatsQuery(
                metric=StatMetric.COUNT,
                time_range=TimeRange(start=now - timedelta(days=91), end=now),
            )
        )
    assert excinfo.value.status_code == 400
    assert "exceeds the maximum" in str(excinfo.value)


@pytest.mark.asyncio
async def test_a_row_the_system_wrote_itself_is_listed_as_collhive_automatic(db):
    """An automatic publish has no admin: NULL admin_user_id, and the
    payload says so (migration 0176's CHECK). Readers show it as CollHive, not as an
    unknown or missing user."""
    system = AdminAction(
        admin_user_id=None,
        action_type=AdminActionType.SERVICE_PUBLISHED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={"automatic": True, "reason": "image_update"},
        timestamp=datetime.now(UTC),
    )
    db.add(system)
    await db.flush()
    listed = {a.id: a for a in await list_admin_actions(limit=100)}
    row = listed[system.id]
    assert row.admin_user_id is None and row.automatic is True
    assert row.admin_user_display_name == "CollHive (automatic)" and row.admin_user_email is None
    got = await get_admin_action(system.id)
    assert got.automatic is True and got.admin_user_display_name == "CollHive (automatic)"
