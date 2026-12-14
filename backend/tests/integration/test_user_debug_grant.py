"""The per-user debug grant ``users.debug_enabled``:
its default, the admin setter (``PATCH /api/admin/users/{id}/debug`` over
``backend.services.admin_users.set_debug_enabled``) and its audit row, and
``GET /api/me``'s ``can_debug``.

The two WebSocket gates that read the flag are pinned in
``test_debug_grant_gates.py``; the dev seed's grant in ``test_dev_seed.py``;
the ``set_user_debug`` tool in ``test_admin_users_admin_tools.py``.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.auth.dev import get_or_create_dev_admin
from backend.auth.jwt import get_current_user
from backend.constants import ENV_DEV_AUTH_BYPASS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    AuthSource,
)
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.main import create_app
from backend.schemas.users import UserDebugRequest
from backend.services.admin_users import set_debug_enabled
from backend.services.errors import ConflictError, NotFoundError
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


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _new_user(*, role: str) -> User:
    return User(
        email=f"{role}-{uuid.uuid4()}@test.local",
        display_name="Some User",
        role=role,
        auth_source=AuthSource.LOCAL,
        active=True,
    )


async def _make_user(db: AsyncSession, *, role: str) -> User:
    user = _new_user(role=role)
    db.add(user)
    await db.flush()
    return user


async def _make_committed_user(sf: async_sessionmaker, *, role: str) -> User:
    async with sf() as s:
        user = _new_user(role=role)
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _delete_committed(sf: async_sessionmaker, *user_ids: uuid.UUID) -> None:
    async with sf() as s:
        await s.execute(delete(AdminAction).where(AdminAction.admin_user_id.in_(user_ids)))
        await s.execute(delete(User).where(User.id.in_(user_ids)))
        await s.commit()


async def _debug_actions(sf: async_sessionmaker, admin_id: uuid.UUID) -> list[AdminAction]:
    async with sf() as s:
        return list(
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin_id,
                        AdminAction.action_type == AdminActionType.USER_DEBUG_ENABLED_CHANGED.value,
                    )
                )
            )
            .scalars()
            .all()
        )


async def _set_and_drain(actor, user_id: uuid.UUID, value: bool):
    before = asyncio.all_tasks()
    result = await set_debug_enabled(actor, user_id, UserDebugRequest(debug_enabled=value))
    await asyncio.gather(*(asyncio.all_tasks() - before))
    return result


# ---------------------------------------------------------------------------
# Default
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_debug_enabled_defaults_to_false_for_every_new_user(db):
    """No user, admin or employee, has the grant by default — including a
    raw insert that omits the column (the server default)."""
    admin = await _make_user(db, role="admin")
    employee = await _make_user(db, role="user")
    raw_id = uuid.uuid4()
    await db.execute(
        User.__table__.insert().values(
            id=raw_id, email=f"raw-{uuid.uuid4()}@test.local", display_name="Raw", role="user"
        )
    )
    ids = [admin.id, employee.id, raw_id]
    rows = (await db.execute(select(User.debug_enabled).where(User.id.in_(ids)))).scalars().all()
    assert rows == [False, False, False]


# ---------------------------------------------------------------------------
# Service — set_debug_enabled
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_debug_enabled_persists_and_writes_the_audit_row(session_factory):
    admin = await _make_committed_user(session_factory, role="admin")
    target = await _make_committed_user(session_factory, role="user")
    try:
        result = await _set_and_drain(admin, target.id, True)
        assert result.debug_enabled is True

        async with session_factory() as s:
            assert (await s.get(User, target.id)).debug_enabled is True
        rows = await _debug_actions(session_factory, admin.id)
        assert len(rows) == 1
        assert rows[0].status == "confirmed"
        assert rows[0].tables_written == ["users"]
        assert rows[0].confirmed_payload == {
            "user_id": str(target.id),
            "email": target.email,
            "previous_debug_enabled": False,
            "debug_enabled": True,
        }

        # Revoke: old -> new recorded the other way round.
        result = await _set_and_drain(admin, target.id, False)
        assert result.debug_enabled is False
        rows = await _debug_actions(session_factory, admin.id)
        assert sorted(
            (r.confirmed_payload["previous_debug_enabled"], r.confirmed_payload["debug_enabled"])
            for r in rows
        ) == [(False, True), (True, False)]
    finally:
        await _delete_committed(session_factory, admin.id, target.id)


@pytest.mark.asyncio
async def test_set_debug_enabled_to_the_current_value_writes_no_audit_row(session_factory):
    admin = await _make_committed_user(session_factory, role="admin")
    target = await _make_committed_user(session_factory, role="user")
    try:
        result = await _set_and_drain(admin, target.id, False)
        assert result.debug_enabled is False
        assert await _debug_actions(session_factory, admin.id) == []
    finally:
        await _delete_committed(session_factory, admin.id, target.id)


@pytest.mark.asyncio
async def test_an_admin_may_grant_debug_to_their_own_account(session_factory):
    admin = await _make_committed_user(session_factory, role="admin")
    try:
        result = await _set_and_drain(admin, admin.id, True)
        assert result.debug_enabled is True
        assert len(await _debug_actions(session_factory, admin.id)) == 1
    finally:
        await _delete_committed(session_factory, admin.id)


@pytest.mark.asyncio
async def test_set_debug_enabled_unknown_user_raises_not_found(db):
    admin = await _make_user(db, role="admin")
    with pytest.raises(NotFoundError):
        await set_debug_enabled(admin, uuid.uuid4(), UserDebugRequest(debug_enabled=True))


@pytest.mark.asyncio
async def test_set_debug_enabled_refuses_the_hidden_dev_seed_user(db, monkeypatch):
    """With the bypass off the seed user is hidden — its grant
    is not settable then, like its profile and personas."""
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    admin = await _make_user(db, role="admin")
    dev_user = await get_or_create_dev_admin(db)
    with pytest.raises(ConflictError):
        await set_debug_enabled(admin, dev_user.id, UserDebugRequest(debug_enabled=False))


# ---------------------------------------------------------------------------
# REST — PATCH /api/admin/users/{id}/debug
# ---------------------------------------------------------------------------


def _app_as(user: User):
    """The REAL ``get_admin_user`` gate: only ``get_current_user`` is
    overridden, with the role read off the row (``is_admin=None``)."""
    app = create_app()

    async def _override_user():
        return make_actor(user, is_admin=None)

    app.dependency_overrides[get_current_user] = _override_user
    return app


@pytest.mark.asyncio
async def test_patch_debug_sets_and_clears_the_flag(db):
    admin = await _make_user(db, role="admin")
    target = await _make_user(db, role="user")
    app = _app_as(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        on = await client.patch(f"/api/admin/users/{target.id}/debug", json={"debug_enabled": True})
        assert on.status_code == 200, on.text
        assert on.json()["debug_enabled"] is True

        listed = await client.get("/api/admin/users", params={"search": target.email})
        assert listed.status_code == 200, listed.text
        assert [u["debug_enabled"] for u in listed.json()["items"]] == [True]
        fetched = await client.get(f"/api/admin/users/{target.id}")
        assert fetched.json()["debug_enabled"] is True

        off = await client.patch(
            f"/api/admin/users/{target.id}/debug", json={"debug_enabled": False}
        )
        assert off.status_code == 200, off.text
        assert off.json()["debug_enabled"] is False


@pytest.mark.asyncio
async def test_patch_debug_is_admin_only(db):
    employee = await _make_user(db, role="user")
    app = _app_as(employee)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/users/{employee.id}/debug", json={"debug_enabled": True}
        )
    assert resp.status_code == 403, resp.text
    assert (await db.get(User, employee.id)).debug_enabled is False


@pytest.mark.asyncio
async def test_patch_debug_requires_auth():
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/users/{uuid.uuid4()}/debug", json={"debug_enabled": True}
        )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_patch_debug_unknown_user_returns_404(db):
    admin = await _make_user(db, role="admin")
    app = _app_as(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/users/{uuid.uuid4()}/debug", json={"debug_enabled": True}
        )
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_patch_debug_missing_body_field_returns_422(db):
    admin = await _make_user(db, role="admin")
    app = _app_as(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(f"/api/admin/users/{admin.id}/debug", json={})
    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# GET /api/me — can_debug
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_me_reports_can_debug_from_the_flag(db):
    user = await _make_user(db, role="user")
    app = _app_as(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        before = await client.get("/api/me")
        assert before.status_code == 200, before.text
        assert before.json()["can_debug"] is False

        user.debug_enabled = True
        await db.flush()
        after = await client.get("/api/me")
        assert after.json()["can_debug"] is True
        assert after.json()["is_dev_seed"] is False


@pytest.mark.asyncio
async def test_api_me_bypass_alone_does_not_report_can_debug(db, monkeypatch):
    """The dev seed WITHOUT the flag (its grant revoked; nothing re-seeds it
    on this path) reports ``is_dev_seed`` but not ``can_debug``."""
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    dev_user = await get_or_create_dev_admin(db)
    dev_user.debug_enabled = False
    await db.flush()
    app = _app_as(dev_user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/me")
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_dev_seed"] is True
    assert resp.json()["can_debug"] is False
