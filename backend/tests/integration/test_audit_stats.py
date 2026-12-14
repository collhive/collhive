"""Integration tests for POST /api/admin/audit/stats/query.

Tests:
  1.  Allowlist enforcement — unknown metric → 422 (Pydantic Literal).
  2.  Allowlist enforcement — unknown dimension → 422.
  3.  Allowlist enforcement — unknown filter field is caught by Pydantic → 422.
  4.  Allowlist enforcement — unknown filter op → 422.
  5.  time dimension filter → 400 (use time_range instead).
  6.  time_range start >= end → 422.
  7.  time_range span > 90 days → 400.
  8.  Basic count — seed 3 rows, expect count=3.
  9.  count grouped by status — verify per-status counts.
  10. time bucket grouping — two rows in different hours → 2 groups.
  11. JSONB token sum — sum_input_tokens correct.
  12. avg/p95 latency — verify avg, and p95 returns a numeric.
  13. 2-dimension group-by (status × skill_group).
  14. user dimension resolves to display_name (not UUID).
  15. Row cap exceeded → 400.
  16. Dimensions > 2 → 422.
  17. Filter: eq on status.
  18. Filter: in on status.
  19. Filter: not_in on status.
  20. supervisor_model dimension resolves to model display_name.

Design notes
  - Per-test rolled-back transactional DB session (standard integration pattern).
  - Auth is bypassed via dependency_overrides.
  - pytest is NOT executed in this repo sandbox — tests are written
    correct-by-construction and still need a pytest run to verify.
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
    AuditStatus,
)
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.tests.integration.conftest import _current_test_session, make_actor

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


async def _make_regular_user(db: AsyncSession, *, display_name: str = "Regular User") -> User:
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


async def _make_llm_model(db: AsyncSession, *, display_name: str = "Test Model") -> LlmModel:
    uid = uuid.uuid4()
    provider = LlmProvider(
        kind="openai_compatible", name=f"prov-{uid}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(
        provider_id=provider.id,
        model_identifier=f"model-{uid}",
        display_name=display_name,
    )
    db.add(model)
    await db.flush()
    return model


async def _make_audit_event(
    db: AsyncSession,
    user: User,
    *,
    status: str = AuditStatus.SUCCESS,
    skill_group: str = "g1",
    skill_name: str | None = "skill-a",
    mcp_server: str | None = "srv1",
    mcp_tool: str | None = "tool1",
    latency_ms: int | None = 100,
    token_usage: dict | None = None,
    supervisor_model_id: uuid.UUID | None = None,
    subagent_model_id: uuid.UUID | None = None,
    timestamp: datetime | None = None,
) -> AuditEvent:
    if token_usage is None:
        token_usage = {"input_tokens": 10, "output_tokens": 20, "requests": 1}
    event = AuditEvent(
        timestamp=timestamp or datetime.now(UTC),
        user_id=user.id,
        user_role="employee",
        skill_group=skill_group,
        skill_name=skill_name,
        supervisor_model_id=supervisor_model_id,
        subagent_model_id=subagent_model_id,
        token_usage=token_usage,
        mcp_server=mcp_server,
        mcp_tool=mcp_tool,
        latency_ms=latency_ms,
        status=status,
    )
    db.add(event)
    await db.flush()
    return event


def _make_app(user: User, db: AsyncSession):
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_admin_user] = _override_user
    return app


def _default_time_range():
    """Return a time_range dict covering the last 24 hours (well within the 90-day cap)."""
    now = datetime.now(UTC)
    return {
        "start": (now - timedelta(hours=2)).isoformat(),
        "end": (now + timedelta(hours=1)).isoformat(),
    }


# ---------------------------------------------------------------------------
# Test 1: unknown metric → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_metric_rejected(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={"metric": "invalid_metric", "time_range": _default_time_range()},
        )
    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# Test 2: unknown dimension → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_dimension_rejected(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "dimensions": ["invalid_dimension"],
                "time_range": _default_time_range(),
            },
        )
    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# Test 3: unknown filter field → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_filter_field_rejected(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "filters": [{"field": "not_a_field", "op": "eq", "value": "x"}],
                "time_range": _default_time_range(),
            },
        )
    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# Test 4: unknown filter op → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_filter_op_rejected(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "filters": [{"field": "status", "op": "like", "value": "success"}],
                "time_range": _default_time_range(),
            },
        )
    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# Test 5: filter on time dimension → 400
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_filter_on_time_dimension_rejected(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "filters": [{"field": "time", "op": "eq", "value": "2026-01-01T00:00:00Z"}],
                "time_range": _default_time_range(),
            },
        )
    assert resp.status_code == 400, resp.text
    assert "time_range" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Test 6: time_range start >= end → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalid_time_range_rejected(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    now = datetime.now(UTC)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "time_range": {
                    "start": now.isoformat(),
                    "end": (now - timedelta(hours=1)).isoformat(),
                }
            },
        )
    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# Test 7: time_range span > 90 days → 400
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_time_range_span_too_wide_rejected(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    now = datetime.now(UTC)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "time_range": {
                    "start": (now - timedelta(days=91)).isoformat(),
                    "end": now.isoformat(),
                }
            },
        )
    assert resp.status_code == 400, resp.text
    assert "90" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Test 8: basic count — seed 3 rows, expect count=3
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_basic_count(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    for _ in range(3):
        await _make_audit_event(db, user)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={"metric": "count", "time_range": _default_time_range()},
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["columns"] == ["count"]
    assert len(data["rows"]) == 1
    assert data["rows"][0][0] == 3


# ---------------------------------------------------------------------------
# Test 9: count grouped by status — verify per-status counts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_count_by_status(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    await _make_audit_event(db, user, status=AuditStatus.SUCCESS)
    await _make_audit_event(db, user, status=AuditStatus.SUCCESS)
    await _make_audit_event(db, user, status=AuditStatus.ERROR)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "metric": "count",
                "dimensions": ["status"],
                "time_range": _default_time_range(),
            },
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "status" in data["columns"]
    assert "count" in data["columns"]
    by_status: dict[str, int] = {row[0]: row[1] for row in data["rows"]}
    assert by_status.get("success") == 2
    assert by_status.get("error") == 1


# ---------------------------------------------------------------------------
# Test 10: time bucket grouping — two rows in different hours → 2 groups
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_time_bucket_grouping(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    now = datetime.now(UTC)
    t1 = now - timedelta(hours=2)
    t2 = now - timedelta(minutes=30)
    await _make_audit_event(db, user, timestamp=t1)
    await _make_audit_event(db, user, timestamp=t2)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "metric": "count",
                "dimensions": ["time"],
                "bucket": "hour",
                "time_range": {
                    "start": (now - timedelta(hours=3)).isoformat(),
                    "end": (now + timedelta(hours=1)).isoformat(),
                },
            },
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["columns"] == ["time", "count"]
    assert len(data["rows"]) == 2


# ---------------------------------------------------------------------------
# Test 11: JSONB token sum — sum_input_tokens correct
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sum_input_tokens(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    await _make_audit_event(
        db, user, token_usage={"input_tokens": 100, "output_tokens": 50, "requests": 1}
    )
    await _make_audit_event(
        db, user, token_usage={"input_tokens": 200, "output_tokens": 75, "requests": 2}
    )
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={"metric": "sum_input_tokens", "time_range": _default_time_range()},
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["columns"] == ["sum_input_tokens"]
    assert data["rows"][0][0] == 300  # 100 + 200


# ---------------------------------------------------------------------------
# Test 12: avg/p95 latency — verify avg, and p95 returns a numeric
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_avg_and_p95_latency(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    latencies = [100, 200, 300, 400, 500]
    for lat in latencies:
        await _make_audit_event(db, user, latency_ms=lat)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Test avg_latency
        resp_avg = await client.post(
            "/api/admin/audit/stats/query",
            json={"metric": "avg_latency", "time_range": _default_time_range()},
        )
        assert resp_avg.status_code == 200, resp_avg.text
        avg_val = resp_avg.json()["rows"][0][0]
        assert abs(float(avg_val) - 300.0) < 1.0  # (100+200+300+400+500)/5 = 300

        # Test p95_latency
        resp_p95 = await client.post(
            "/api/admin/audit/stats/query",
            json={"metric": "p95_latency", "time_range": _default_time_range()},
        )
        assert resp_p95.status_code == 200, resp_p95.text
        p95_val = resp_p95.json()["rows"][0][0]
        assert p95_val is not None
        assert float(p95_val) > 0


# ---------------------------------------------------------------------------
# Test 13: 2-dimension group-by (status × skill_group)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_dimension_group_by(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    await _make_audit_event(db, user, status=AuditStatus.SUCCESS, skill_group="g1")
    await _make_audit_event(db, user, status=AuditStatus.SUCCESS, skill_group="g2")
    await _make_audit_event(db, user, status=AuditStatus.ERROR, skill_group="g1")
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "metric": "count",
                "dimensions": ["status", "skill_group"],
                "time_range": _default_time_range(),
            },
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "status" in data["columns"]
    assert "skill_group" in data["columns"]
    assert "count" in data["columns"]
    # 3 unique (status, skill_group) combos
    assert len(data["rows"]) == 3


# ---------------------------------------------------------------------------
# Test 14: user dimension resolves to display_name (not UUID)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_user_dimension_resolves_display_name(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db, display_name="Alice Wonderland")
    await _make_audit_event(db, user)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "metric": "count",
                "dimensions": ["user"],
                "time_range": _default_time_range(),
            },
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "user" in data["columns"]
    user_col_idx = data["columns"].index("user")
    user_values = [row[user_col_idx] for row in data["rows"]]
    assert "Alice Wonderland" in user_values
    # Ensure no UUID-like strings in the user column
    for val in user_values:
        if val is not None:
            assert "-" not in val or " " in val, f"Looks like a UUID: {val}"


# ---------------------------------------------------------------------------
# Test 15: row cap exceeded → 400
# (We monkeypatch STATS_MAX_ROWS to a tiny value to avoid seeding 10k rows.)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_row_cap_exceeded(db, monkeypatch):
    # Patch-where-imported: the cap is read in backend.services.audit (the
    # query assembler moved there), not the REST adapter.
    import backend.constants as constants_module
    import backend.services.audit as audit_service_module

    monkeypatch.setattr(constants_module, "STATS_MAX_ROWS", 2)
    monkeypatch.setattr(audit_service_module, "STATS_MAX_ROWS", 2)

    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    # Seed 3 rows with distinct skill_groups so the GROUP BY produces 3 groups.
    for i in range(3):
        await _make_audit_event(db, user, skill_group=f"group-{i}")
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "metric": "count",
                "dimensions": ["skill_group"],
                "time_range": _default_time_range(),
            },
        )
    assert resp.status_code == 400, resp.text
    assert "10 000" in resp.json()["detail"] or "rows" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Test 16: more than 2 dimensions → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_too_many_dimensions_rejected(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "dimensions": ["status", "skill_group", "user_role"],
                "time_range": _default_time_range(),
            },
        )
    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# Test 17: filter eq on status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_filter_eq_status(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    await _make_audit_event(db, user, status=AuditStatus.SUCCESS)
    await _make_audit_event(db, user, status=AuditStatus.ERROR)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "metric": "count",
                "filters": [{"field": "status", "op": "eq", "value": "success"}],
                "time_range": _default_time_range(),
            },
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["rows"][0][0] == 1


# ---------------------------------------------------------------------------
# Test 18: filter in on status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_filter_in_status(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    await _make_audit_event(db, user, status=AuditStatus.SUCCESS)
    await _make_audit_event(db, user, status=AuditStatus.ERROR)
    await _make_audit_event(db, user, status=AuditStatus.RBAC_DENIED)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "metric": "count",
                "filters": [{"field": "status", "op": "in", "value": ["success", "error"]}],
                "time_range": _default_time_range(),
            },
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["rows"][0][0] == 2


# ---------------------------------------------------------------------------
# Test 19: filter not_in on status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_filter_not_in_status(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    await _make_audit_event(db, user, status=AuditStatus.SUCCESS)
    await _make_audit_event(db, user, status=AuditStatus.ERROR)
    await _make_audit_event(db, user, status=AuditStatus.RBAC_DENIED)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "metric": "count",
                "filters": [{"field": "status", "op": "not_in", "value": ["success", "error"]}],
                "time_range": _default_time_range(),
            },
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    # Only rbac_denied remains
    assert data["rows"][0][0] == 1


# ---------------------------------------------------------------------------
# Test 20: supervisor_model dimension resolves to display_name
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_supervisor_model_dimension_resolves_display_name(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    model = await _make_llm_model(db, display_name="Claude Opus 4.5")
    await _make_audit_event(db, user, supervisor_model_id=model.id)
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/audit/stats/query",
            json={
                "metric": "count",
                "dimensions": ["supervisor_model"],
                "time_range": _default_time_range(),
            },
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "supervisor_model" in data["columns"]
    model_col_idx = data["columns"].index("supervisor_model")
    model_values = [row[model_col_idx] for row in data["rows"]]
    assert "Claude Opus 4.5" in model_values
