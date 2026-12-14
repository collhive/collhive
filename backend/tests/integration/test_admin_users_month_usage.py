"""The Admin > Users "This month" tokens and estimated-cost column
and its sort. The month is the calendar month in UTC; the values come from the
same audit rows (and cost snapshot) as the Stats Explorer."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.main import create_app
from backend.services.admin_users import list_users
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_audit_stats import ASYNC_URL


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


async def _user(db, name: str, role: str = "user") -> User:
    u = User(
        email=f"{name}-{uuid.uuid4()}@t.local",
        display_name=name,
        sso_subject=f"s-{uuid.uuid4()}",
        role=role,
    )
    db.add(u)
    await db.flush()
    return u


async def _row(db, user, *, i, o, cost, partial=False, when=None, snapshot=True):
    db.add(
        AuditEvent(
            timestamp=when or datetime.now(UTC),
            user_id=user.id,
            user_role="user",
            status="success",
            token_usage={"input_tokens": i, "output_tokens": o, "requests": 1, "calls": []},
            cost_usd=Decimal(cost) if snapshot and cost is not None else None,
            cost_partial=partial if snapshot else None,
            cost_details=[] if snapshot else None,
        )
    )
    await db.flush()


def _month_start() -> datetime:
    now = datetime.now(UTC)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def _by_name(db, **kw) -> dict:
    out = await list_users(search="@t.local", limit=100, **kw)
    return {u.display_name: u for u in out.items}


@pytest.mark.asyncio
async def test_this_month_tokens_and_cost_per_user(db):
    a = await _user(db, "aaa")
    b = await _user(db, "bbb")
    idle = await _user(db, "idle")
    await _row(db, a, i=1000, o=100, cost="0.01000000")
    await _row(db, a, i=500, o=50, cost="0.00500000")
    await _row(db, b, i=10, o=5, cost="0.00100000")

    users = await _by_name(db)

    assert users["aaa"].month_tokens == 1650
    assert Decimal(users["aaa"].month_cost_usd) == Decimal("0.015")
    assert users["aaa"].month_cost_partial is False
    assert users["bbb"].month_tokens == 15
    assert users["idle"].month_tokens == 0
    assert Decimal(users["idle"].month_cost_usd) == 0
    assert users["idle"].month_cost_partial is False
    assert idle.id


@pytest.mark.asyncio
async def test_last_month_is_not_this_month(db):
    a = await _user(db, "aaa")
    await _row(db, a, i=999, o=1, cost="9.00000000", when=_month_start() - timedelta(seconds=1))
    await _row(db, a, i=10, o=0, cost="0.00100000", when=_month_start() + timedelta(seconds=1))

    users = await _by_name(db)

    assert users["aaa"].month_tokens == 10
    assert Decimal(users["aaa"].month_cost_usd) == Decimal("0.001")


@pytest.mark.asyncio
async def test_partial_snapshots_and_old_rows_make_the_users_month_partial(db):
    a = await _user(db, "aaa")
    b = await _user(db, "bbb")
    c = await _user(db, "ccc")
    await _row(db, a, i=1, o=1, cost="0.1", partial=True)
    await _row(db, b, i=1, o=1, cost=None, snapshot=False)  # before the snapshot existed
    await _row(db, c, i=1, o=1, cost="0.1")

    users = await _by_name(db)

    assert users["aaa"].month_cost_partial is True
    assert users["bbb"].month_cost_partial is True
    assert users["ccc"].month_cost_partial is False


@pytest.mark.asyncio
async def test_sort_by_month_cost_and_tokens_both_ways_across_the_whole_list(db):
    a = await _user(db, "aaa")  # many tokens, cheap
    b = await _user(db, "bbb")  # few tokens, dear
    c = await _user(db, "ccc")  # nothing
    await _row(db, a, i=9000, o=0, cost="0.00100000")
    await _row(db, b, i=10, o=0, cost="5.00000000")

    def names(out):
        return [u.display_name for u in out.items]

    assert names(await list_users(search="@t.local", sort="month_cost", order="desc")) == [
        "bbb",
        "aaa",
        "ccc",
    ]
    assert names(await list_users(search="@t.local", sort="month_cost", order="asc")) == [
        "ccc",
        "aaa",
        "bbb",
    ]
    assert names(await list_users(search="@t.local", sort="month_tokens", order="desc")) == [
        "aaa",
        "bbb",
        "ccc",
    ]
    assert names(await list_users(search="@t.local", sort="month_tokens", order="asc")) == [
        "ccc",
        "bbb",
        "aaa",
    ]
    # the default stays by name
    assert names(await list_users(search="@t.local")) == ["aaa", "bbb", "ccc"]
    assert c.id


@pytest.mark.asyncio
async def test_sorting_pages_over_the_whole_list_not_the_page(db):
    users = [await _user(db, f"u{n}") for n in range(4)]
    for n, u in enumerate(users):
        await _row(db, u, i=(n + 1) * 100, o=0, cost=f"0.0{n + 1}")

    first = await list_users(
        search="@t.local", sort="month_tokens", order="desc", limit=2, offset=0
    )
    second = await list_users(
        search="@t.local", sort="month_tokens", order="desc", limit=2, offset=2
    )

    assert [u.display_name for u in first.items] == ["u3", "u2"]
    assert [u.display_name for u in second.items] == ["u1", "u0"]
    assert first.total == 4


@pytest.mark.asyncio
async def test_rest_sort_params(db):
    admin = await _user(db, "adm", role="admin")
    a = await _user(db, "aaa")
    b = await _user(db, "bbb")
    await _row(db, a, i=1, o=0, cost="1.00000000")
    await _row(db, b, i=1, o=0, cost="2.00000000")
    app = create_app()

    async def _override():
        return make_actor(admin)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            "/api/admin/users",
            params={"search": "@t.local", "sort": "month_cost", "order": "desc"},
        )
        assert resp.status_code == 200, resp.text
        names = [u["display_name"] for u in resp.json()["items"]]
        assert names.index("bbb") < names.index("aaa") < names.index("adm")
        bbb = next(u for u in resp.json()["items"] if u["display_name"] == "bbb")
        assert Decimal(bbb["month_cost_usd"]) == Decimal("2")
        assert bbb["month_tokens"] == 1
        assert bbb["month_cost_partial"] is False

        bad = await client.get("/api/admin/users", params={"sort": "email_hack"})
        assert bad.status_code == 422
