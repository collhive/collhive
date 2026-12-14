"""Integration tests for GET /api/admin/automations/runs/summary.

Tests:
  1. Non-admin -> 403 (the REAL ``get_admin_user`` gate, not overridden).
  2. No runs at all -> every count zero, in both windows.
  3. Buckets correctly: a run started today counts in BOTH `today` and
     `last_7_days`; a run started 3 days ago counts ONLY in `last_7_days`;
     a run started 10 days ago counts in NEITHER.
  4. Groups by status correctly, and `total` is the sum.
  4b. `failed` sums error + rbac_denied + policy_blocked + autonomy_denied
      — NOT `error` alone ("Failed runs" on the Overview used to read `today.error`,
      silently undercounting the other three ways a run can fail).
  5. Admin-wide: runs owned by two DIFFERENT users are both counted (no
     ownership scoping at all — the entire point of this endpoint).

Design notes
  - Per-test rolled-back transactional DB session (standard integration
    pattern — mirrors test_audit_stats.py exactly).
  - Auth is bypassed via dependency_overrides for the admin-gated tests;
    test 1 overrides ONLY get_current_user, leaving the real get_admin_user gate live.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationRunStatus,
)
from backend.db.models.automations import Automation, AutomationInstance, AutomationRun
from backend.db.models.identity import User
from backend.main import create_app
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_regular_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"user-{uid}@test.local",
        display_name="Regular User",
        sso_subject=f"sub-{uid}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_run(
    db: AsyncSession,
    owner: User,
    *,
    status: str = AutomationRunStatus.SUCCESS,
    started_at: datetime | None = None,
) -> AutomationRun:
    """A minimal Automation -> AutomationInstance -> AutomationRun chain,
    one fresh blueprint+instance per run (no reuse needed — this endpoint
    counts runs, not instances)."""
    uid = uuid.uuid4()
    automation = Automation(user_id=owner.id, display_name=f"Test Automation {uid}")
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(blueprint_id=automation.id, user_id=owner.id)
    db.add(instance)
    await db.flush()
    run = AutomationRun(
        instance_id=instance.id,
        trigger="manual",
        status=status,
        started_at=started_at or datetime.now(UTC),
    )
    db.add(run)
    await db.flush()
    return run


def _make_app(user: User, *, admin_gate_live: bool = False):
    app = create_app()

    async def _override_user():
        return make_actor(user, is_admin=not admin_gate_live)

    app.dependency_overrides[get_current_user] = _override_user
    if not admin_gate_live:
        app.dependency_overrides[get_admin_user] = _override_user
    return app


URL = "/api/admin/automations/runs/summary"


# ---------------------------------------------------------------------------
# Test 1: non-admin -> 403 (the real get_admin_user gate)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_admin_forbidden(db):
    user = await _make_regular_user(db)
    app = create_app()

    async def _override_user():
        return make_actor(user, is_admin=None)

    app.dependency_overrides[get_current_user] = _override_user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(URL)
    assert resp.status_code == 403, resp.text


# ---------------------------------------------------------------------------
# Test 2: no runs at all -> every count zero
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_runs_is_all_zero(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(URL)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["today"]["total"] == 0
    assert body["today"]["success"] == 0
    assert body["today"]["failed"] == 0
    assert body["last_7_days"]["total"] == 0


# ---------------------------------------------------------------------------
# Test 3: time-window bucketing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_buckets_by_time_window(db):
    admin = await _make_admin_user(db)
    now = datetime.now(UTC)

    await _make_run(db, admin, status=AutomationRunStatus.SUCCESS, started_at=now)
    await _make_run(
        db, admin, status=AutomationRunStatus.SUCCESS, started_at=now - timedelta(days=3)
    )
    await _make_run(
        db, admin, status=AutomationRunStatus.SUCCESS, started_at=now - timedelta(days=10)
    )

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(URL)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Only the "now" run is within today's calendar-day boundary.
    assert body["today"]["total"] == 1
    # "now" + the 3-days-ago run are both within the rolling 7-day window;
    # the 10-days-ago run is not.
    assert body["last_7_days"]["total"] == 2


# ---------------------------------------------------------------------------
# Test 4: grouped by status, total is the sum
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_groups_by_status(db):
    admin = await _make_admin_user(db)
    now = datetime.now(UTC)

    await _make_run(db, admin, status=AutomationRunStatus.SUCCESS, started_at=now)
    await _make_run(db, admin, status=AutomationRunStatus.SUCCESS, started_at=now)
    await _make_run(db, admin, status=AutomationRunStatus.ERROR, started_at=now)
    await _make_run(db, admin, status=AutomationRunStatus.RBAC_DENIED, started_at=now)

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(URL)
    assert resp.status_code == 200, resp.text
    today = resp.json()["today"]
    assert today["success"] == 2
    assert today["error"] == 1
    assert today["rbac_denied"] == 1
    assert today["policy_blocked"] == 0
    assert today["total"] == 4


# ---------------------------------------------------------------------------
# Test 4b: `failed` sums error + rbac_denied + policy_blocked +
# autonomy_denied
# — success/running/clarification/paused_reconsent are NOT failures.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_sums_all_four_failure_statuses_not_just_error(db):
    admin = await _make_admin_user(db)
    now = datetime.now(UTC)

    await _make_run(db, admin, status=AutomationRunStatus.SUCCESS, started_at=now)
    await _make_run(db, admin, status=AutomationRunStatus.RUNNING, started_at=now)
    await _make_run(db, admin, status=AutomationRunStatus.CLARIFICATION, started_at=now)
    await _make_run(db, admin, status=AutomationRunStatus.PAUSED_RECONSENT, started_at=now)
    await _make_run(db, admin, status=AutomationRunStatus.ERROR, started_at=now)
    await _make_run(db, admin, status=AutomationRunStatus.RBAC_DENIED, started_at=now)
    await _make_run(db, admin, status=AutomationRunStatus.POLICY_BLOCKED, started_at=now)
    await _make_run(db, admin, status=AutomationRunStatus.AUTONOMY_DENIED, started_at=now)

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(URL)
    assert resp.status_code == 200, resp.text
    today = resp.json()["today"]
    assert today["total"] == 8
    # The four real failure statuses, summed — not `error` alone.
    assert today["failed"] == 4
    # The other four statuses are NOT counted as failures.
    assert today["success"] == 1
    assert today["running"] == 1
    assert today["clarification"] == 1
    assert today["paused_reconsent"] == 1


# ---------------------------------------------------------------------------
# Test 5: admin-wide — runs owned by two different users are both counted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_counts_across_every_owner(db):
    admin = await _make_admin_user(db)
    owner_a = await _make_regular_user(db)
    owner_b = await _make_regular_user(db)
    now = datetime.now(UTC)

    await _make_run(db, owner_a, status=AutomationRunStatus.SUCCESS, started_at=now)
    await _make_run(db, owner_b, status=AutomationRunStatus.SUCCESS, started_at=now)

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(URL)
    assert resp.status_code == 200, resp.text
    assert resp.json()["today"]["total"] == 2
