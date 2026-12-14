"""Employee Tool Calls search: ``list_audit_events`` filters,
the 30-day default window / 90-day range limit, keyset paging, and the
``GET /api/admin/audit/events`` adapter. Read-only over the append-only
``audit_tool_calls``; fixture rows are written directly (tests are exempt)."""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import (
    AUDIT_SEARCH_DEFAULT_DAYS,
    AUDIT_SEARCH_MAX_LIMIT,
    AUDIT_SEARCH_MAX_RANGE_DAYS,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStatus,
)
from backend.db.models.configuration import McpServer
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.main import create_app
from backend.services.audit import list_audit_events
from backend.services.errors import ValidationError
from backend.tests.integration.conftest import _current_test_session, make_actor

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


async def _user(db, *, role="user", email=None, display_name="Plain Person") -> User:
    uid = uuid.uuid4()
    u = User(
        email=email or f"u-{uid}@test.local",
        display_name=display_name,
        sso_subject=f"sub-{uid}",
        role=role,
    )
    db.add(u)
    await db.flush()
    return u


async def _ev(db, user, *, ago=timedelta(minutes=1), **kw) -> AuditEvent:
    kw.setdefault("status", AuditStatus.SUCCESS)
    ev = AuditEvent(
        timestamp=kw.pop("timestamp", None) or datetime.now(UTC) - ago,
        user_id=user.id,
        user_role="user",
        **kw,
    )
    db.add(ev)
    await db.flush()
    return ev


def _ids(page):
    return [e.id for e in page.items]


@pytest.mark.asyncio
async def test_q_matches_each_name_field_case_insensitively(db):
    token = uuid.uuid4().hex[:8]
    u = await _user(db, email=f"zed-{token}@test.local", display_name=f"Quentin {token}")
    other = await _user(db)
    server = McpServer(display_name=f"Billing {token}", base_url="https://b.example")
    db.add(server)
    await db.flush()
    by_tool = await _ev(db, other, mcp_tool=f"Create_Order_{token}")
    by_server = await _ev(db, other, mcp_server_id=server.id, mcp_server="old-name")
    by_deleted = await _ev(db, other, mcp_server=f"Gone Server {token}")
    by_skill = await _ev(db, other, skill_name=f"Triage {token}")
    by_email = await _ev(db, u)

    assert _ids(await list_audit_events(q=f"create_order_{token}")) == [by_tool.id]
    assert _ids(await list_audit_events(q=f"BILLING {token}")) == [by_server.id]
    assert _ids(await list_audit_events(q=f"gone server {token}")) == [by_deleted.id]
    assert _ids(await list_audit_events(q=f"triage {token}")) == [by_skill.id]
    assert _ids(await list_audit_events(q=f"zed-{token}")) == [by_email.id]
    assert _ids(await list_audit_events(q=f"quentin {token}")) == [by_email.id]


@pytest.mark.asyncio
async def test_q_ignores_arguments_and_response_summary(db):
    token = uuid.uuid4().hex
    u = await _user(db)
    await _ev(db, u, arguments={"note": token}, response_summary=f"secret {token}")
    assert (await list_audit_events(q=token)).items == []


@pytest.mark.asyncio
async def test_q_escapes_like_wildcards(db):
    token = uuid.uuid4().hex[:8]
    u = await _user(db)
    lit = await _ev(db, u, mcp_tool=f"a%b_{token}")
    await _ev(db, u, mcp_tool=f"axxb{token}")
    assert _ids(await list_audit_events(q=f"a%b_{token}")) == [lit.id]
    assert (await list_audit_events(q=f"%{token}")).items == []  # no row has a literal % before it
    assert (await list_audit_events(q=f"a_b{token}")).items == []
    esc = await _ev(db, u, mcp_tool=f"back\\slash{token}")
    assert _ids(await list_audit_events(q=f"back\\slash{token}")) == [esc.id]


@pytest.mark.asyncio
async def test_exact_filters_and_combination(db):
    a = await _user(db)
    b = await _user(db)
    server = McpServer(display_name=f"S {uuid.uuid4().hex[:8]}", base_url="https://s.example")
    db.add(server)
    await db.flush()
    e1 = await _ev(db, a, status=AuditStatus.ERROR, mcp_server_id=server.id, mcp_tool="tool1")
    e2 = await _ev(db, a, status=AuditStatus.SUCCESS, mcp_server_id=server.id, mcp_tool="tool1")
    e3 = await _ev(db, b, status=AuditStatus.ERROR, mcp_tool="tool1")

    assert set(_ids(await list_audit_events(user_id=a.id))) == {e1.id, e2.id}
    assert _ids(await list_audit_events(user_id=a.id, status=AuditStatus.ERROR)) == [e1.id]
    assert set(_ids(await list_audit_events(mcp_server_id=server.id))) == {e1.id, e2.id}
    assert _ids(
        await list_audit_events(
            mcp_server_id=server.id, status=AuditStatus.SUCCESS, user_id=a.id, q="TOOL1"
        )
    ) == [e2.id]
    assert set(_ids(await list_audit_events(status=AuditStatus.ERROR, user_id=b.id))) == {e3.id}


@pytest.mark.asyncio
async def test_default_window_is_30_days(db):
    u = await _user(db)
    inside = await _ev(db, u, ago=timedelta(days=AUDIT_SEARCH_DEFAULT_DAYS - 1))
    await _ev(db, u, ago=timedelta(days=AUDIT_SEARCH_DEFAULT_DAYS + 1))
    assert _ids(await list_audit_events(user_id=u.id)) == [inside.id]


@pytest.mark.asyncio
async def test_explicit_range_reaches_older_rows_and_is_inclusive_bounded(db):
    u = await _user(db)
    old = await _ev(db, u, ago=timedelta(days=60))
    await _ev(db, u, ago=timedelta(days=1))
    now = datetime.now(UTC)
    page = await list_audit_events(
        user_id=u.id, time_from=now - timedelta(days=70), time_to=now - timedelta(days=50)
    )
    assert _ids(page) == [old.id]


@pytest.mark.asyncio
async def test_range_limit_and_order_are_refused(db):
    now = datetime.now(UTC)
    with pytest.raises(ValidationError) as ei:
        await list_audit_events(
            time_from=now - timedelta(days=AUDIT_SEARCH_MAX_RANGE_DAYS + 1), time_to=now
        )
    assert str(AUDIT_SEARCH_MAX_RANGE_DAYS) in str(ei.value)
    assert ei.value.status_code == 422
    await list_audit_events(
        time_from=now - timedelta(days=AUDIT_SEARCH_MAX_RANGE_DAYS), time_to=now
    )  # exactly the limit is fine
    with pytest.raises(ValidationError) as ei:
        await list_audit_events(time_from=now, time_to=now - timedelta(days=1))
    assert ei.value.status_code == 422


@pytest.mark.asyncio
async def test_only_from_or_only_to_fills_the_other_end_within_limit(db):
    now = datetime.now(UTC)
    with pytest.raises(ValidationError):
        # from 100 days ago with to defaulting to now: over the limit
        await list_audit_events(time_from=now - timedelta(days=100))
    await list_audit_events(time_to=now - timedelta(days=200))  # from = to - 30d, fine


@pytest.mark.asyncio
async def test_keyset_paging_with_equal_timestamps_neither_skips_nor_repeats(db):
    u = await _user(db)
    same = datetime.now(UTC) - timedelta(minutes=5)
    rows = [await _ev(db, u, timestamp=same) for _ in range(7)]
    rows += [await _ev(db, u, timestamp=same - timedelta(minutes=1)) for _ in range(3)]
    seen: list = []
    cursor = None
    pages = 0
    while True:
        page = await list_audit_events(user_id=u.id, limit=3, cursor=cursor)
        seen += _ids(page)
        pages += 1
        cursor = page.next_cursor
        if cursor is None:
            break
    assert pages == 4
    assert len(seen) == 10 and set(seen) == {r.id for r in rows}
    expected = sorted(rows, key=lambda r: (r.timestamp, r.id), reverse=True)
    assert seen == [r.id for r in expected]


@pytest.mark.asyncio
async def test_last_page_has_no_cursor_and_limit_is_capped(db):
    u = await _user(db)
    await _ev(db, u)
    assert (await list_audit_events(user_id=u.id, limit=1)).next_cursor is None
    page = await list_audit_events(user_id=u.id, limit=AUDIT_SEARCH_MAX_LIMIT * 5)
    assert len(page.items) == 1
    with pytest.raises(ValidationError):
        await list_audit_events(cursor="not-a-cursor")


def _client(user: User, *, admin=True):
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=admin)

    app.dependency_overrides[get_current_user] = _override
    if admin:
        app.dependency_overrides[get_admin_user] = _override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_api_returns_page_shape_filters_and_pages(db):
    admin = await _user(db, role="admin")
    token = uuid.uuid4().hex[:8]
    for i in range(3):
        await _ev(db, admin, mcp_tool=f"tool_{token}", ago=timedelta(minutes=i + 1))
    async with _client(admin) as c:
        r = await c.get("/api/admin/audit/events", params={"q": token, "limit": 2})
        assert r.status_code == 200, r.text
        body = r.json()
        assert len(body["items"]) == 2 and body["next_cursor"]
        r2 = await c.get(
            "/api/admin/audit/events",
            params={"q": token, "limit": 2, "cursor": body["next_cursor"]},
        )
        assert len(r2.json()["items"]) == 1 and r2.json()["next_cursor"] is None
        bad = await c.get("/api/admin/audit/events", params={"status": "nonsense"})
        assert bad.status_code == 422
        now = datetime.now(UTC)
        wide = await c.get(
            "/api/admin/audit/events",
            params={"from": (now - timedelta(days=91)).isoformat(), "to": now.isoformat()},
        )
        assert wide.status_code == 422
        assert str(AUDIT_SEARCH_MAX_RANGE_DAYS) in wide.text
        inverted = await c.get(
            "/api/admin/audit/events",
            params={"from": now.isoformat(), "to": (now - timedelta(days=1)).isoformat()},
        )
        assert inverted.status_code == 422
        over = await c.get("/api/admin/audit/events", params={"limit": AUDIT_SEARCH_MAX_LIMIT + 1})
        assert over.status_code == 422


@pytest.mark.asyncio
async def test_api_is_admin_only(db):
    user = await _user(db, role="user")
    async with _client(user, admin=False) as c:
        r = await c.get("/api/admin/audit/events")
    assert r.status_code == 403


# ---------------------------------------------------------------------------
# Index-friendly q, safety net, garbage input
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_q_under_three_characters_is_refused(db):
    for short in ("a", "ab", " ab "):
        with pytest.raises(ValidationError) as ei:
            await list_audit_events(q=short)
        assert ei.value.status_code == 422
        assert "3" in str(ei.value)
    # blank is "no search", three characters is fine
    await list_audit_events(q="   ")
    await list_audit_events(q="abc")


@pytest.mark.asyncio
async def test_q_with_a_nul_byte_or_over_200_characters_is_a_422(db):
    for bad in ("abc\x00def", "x" * 201):
        with pytest.raises(ValidationError) as ei:
            await list_audit_events(q=bad)
        assert ei.value.status_code == 422


@pytest.mark.asyncio
async def test_unrepresentable_dates_are_a_422_not_a_500(db):
    from datetime import timezone

    plus14 = timezone(timedelta(hours=14))
    minus12 = timezone(timedelta(hours=-12))
    for kw in (
        {
            "time_from": datetime(1, 1, 1, tzinfo=plus14),
            "time_to": datetime(1, 1, 2, tzinfo=plus14),
        },
        {"time_to": datetime(1, 1, 1, tzinfo=plus14)},
        {"time_to": datetime(9999, 12, 31, 23, tzinfo=minus12)},
    ):
        with pytest.raises(ValidationError) as ei:
            await list_audit_events(**kw)
        assert ei.value.status_code == 422


@pytest.mark.asyncio
async def test_api_garbage_input_is_a_422(db):
    admin = await _user(db, role="admin")
    async with _client(admin) as c:
        for params in (
            {"from": "0001-01-01T00:00:00+14:00", "to": "0001-01-02T00:00:00+14:00"},
            {"to": "0001-01-01T00:00:00+14:00"},
            {"to": "9999-12-31T23:00:00-12:00"},
            {"q": "abc\x00def"},
            {"q": "ab"},
            {"q": "x" * 201},
        ):
            r = await c.get("/api/admin/audit/events", params=params)
            assert r.status_code == 422, (params, r.status_code, r.text[:200])


@pytest.mark.asyncio
async def test_to_bound_is_exclusive(db):
    u = await _user(db)
    edge = datetime.now(UTC) - timedelta(days=3)
    on_edge = await _ev(db, u, timestamp=edge)
    before = await _ev(db, u, timestamp=edge - timedelta(seconds=1))
    page = await list_audit_events(user_id=u.id, time_from=edge - timedelta(days=1), time_to=edge)
    assert _ids(page) == [before.id]
    assert on_edge.id not in _ids(page)


@pytest.mark.asyncio
async def test_limit_above_the_cap_is_clamped_by_the_service(db):
    u = await _user(db)
    cap = 200
    base = datetime.now(UTC) - timedelta(hours=1)
    for i in range(cap + 3):
        db.add(
            AuditEvent(
                timestamp=base - timedelta(seconds=i),
                user_id=u.id,
                user_role="user",
                status=AuditStatus.SUCCESS,
            )
        )
    await db.flush()
    page = await list_audit_events(user_id=u.id, limit=cap + 50)
    assert len(page.items) == cap
    assert page.next_cursor is not None


class _TableLock:
    """Holds ACCESS EXCLUSIVE on audit_tool_calls from a second connection, so a search
    waits on the lock and ``statement_timeout`` cancels it deterministically."""

    async def __aenter__(self):
        from sqlalchemy import text

        self.engine = create_async_engine(ASYNC_URL)
        self.conn = await self.engine.connect()
        await self.conn.begin()
        await self.conn.execute(text("LOCK TABLE audit_tool_calls IN ACCESS EXCLUSIVE MODE"))
        return self

    async def __aexit__(self, *exc):
        await self.conn.rollback()
        await self.conn.close()
        await self.engine.dispose()


@pytest.mark.asyncio
async def test_statement_timeout_is_a_422_asking_to_narrow(db, monkeypatch):
    import backend.services.audit as audit_service

    monkeypatch.setattr(audit_service, "AUDIT_SEARCH_TIMEOUT_MS", 1)
    async with _TableLock():
        with pytest.raises(ValidationError) as ei:
            await list_audit_events(q="anything")
    assert ei.value.status_code == 422
    assert "too long" in str(ei.value)
    assert "Narrow" in str(ei.value)


@pytest.mark.asyncio
async def test_name_matches_still_combine_after_the_id_rewrite(db):
    token = uuid.uuid4().hex[:8]
    u = await _user(db, email=f"findme-{token}@test.local", display_name=f"Name {token}")
    other = await _user(db)
    server = McpServer(display_name=f"Srv {token}", base_url="https://s.example")
    db.add(server)
    await db.flush()
    by_user = await _ev(db, u, mcp_tool="x_tool")
    by_server = await _ev(db, other, mcp_server_id=server.id)
    renamed = await _ev(db, other, mcp_server_id=server.id, mcp_server=f"Old {token}")
    unrelated = await _ev(db, other)
    got = set(_ids(await list_audit_events(q=token)))
    # a live server is matched by its CURRENT name; the recorded one only counts once it is gone
    assert got == {by_user.id, by_server.id, renamed.id}
    assert unrelated.id not in got


# ---------------------------------------------------------------------------
# Custom plans, settings that do not leak, recorded-name rule
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recorded_name_of_a_live_renamed_server_is_not_searched(db):
    token = uuid.uuid4().hex[:8]
    u = await _user(db)
    live = McpServer(display_name=f"Current Name {token}", base_url="https://c.example")
    db.add(live)
    await db.flush()
    await _ev(db, u, mcp_server_id=live.id, mcp_server=f"Legacy Billing {token}")
    gone = await _ev(db, u, mcp_server=f"Legacy Billing {token}")  # server deleted: id NULL
    page = await list_audit_events(q=f"legacy billing {token}")
    assert _ids(page) == [gone.id]


async def _setting(engine, name: str) -> tuple[str, int]:
    from sqlalchemy import text

    async with engine.connect() as c:
        value = (await c.execute(text(f"SHOW {name}"))).scalar()
        pid = (await c.execute(text("SELECT pg_backend_pid()"))).scalar()
    return value, pid


@pytest.mark.asyncio
async def test_search_pins_custom_plans_and_its_settings_do_not_outlive_the_transaction(
    monkeypatch,
):
    """asyncpg caches prepared statements per connection; from the 6th run a generic plan
    can replace the index-driven one. The search sets plan_cache_mode and statement_timeout
    transaction-locally: seen by the 7 runs, gone on the same pooled connection afterwards -
    also after a run that timed out."""
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import async_sessionmaker

    import backend.services.audit as audit_service
    from backend.services._session import override_session_factory

    engine = create_async_engine(ASYNC_URL, pool_size=1, max_overflow=0)
    seen: list[tuple[str, object]] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _capture(conn, cursor, statement, parameters, context, executemany):
        seen.append((statement, parameters))

    try:
        default_timeout, pid = await _setting(engine, "statement_timeout")
        default_mode, _ = await _setting(engine, "plan_cache_mode")
        factory = async_sessionmaker(engine, expire_on_commit=False)
        with override_session_factory(factory):
            for _ in range(7):
                seen.clear()
                await list_audit_events(q="abcdef")
                # (name, value, is_local): local = it ends with the transaction
                flat = [v for s, p in seen if "set_config" in s for v in tuple(p)]
                calls = {flat[i]: tuple(flat[i : i + 3]) for i in range(0, len(flat), 3)}
                assert calls["plan_cache_mode"] == ("plan_cache_mode", "force_custom_plan", True)
                assert calls["statement_timeout"][2] is True, calls
                main = next(i for i, (s, _) in enumerate(seen) if "FROM audit_tool_calls" in s)
                setter = next(i for i, (s, _) in enumerate(seen) if "set_config" in s)
                assert setter < main
            assert await _setting(engine, "statement_timeout") == (default_timeout, pid)
            assert await _setting(engine, "plan_cache_mode") == (default_mode, pid)

            monkeypatch.setattr(audit_service, "AUDIT_SEARCH_TIMEOUT_MS", 1)
            async with _TableLock():
                with pytest.raises(ValidationError):
                    await list_audit_events(q="abcdef")
        assert await _setting(engine, "statement_timeout") == (default_timeout, pid)
        assert await _setting(engine, "plan_cache_mode") == (default_mode, pid)
    finally:
        await engine.dispose()
