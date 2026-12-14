"""The per-user Show-usage boxes ``users.usage_show_*``: their
default, the admin setter (``PATCH /api/admin/users/{id}/usage-visibility`` over
``backend.services.admin_users.set_usage_boxes``), its audit row, and ``GET
/api/me``'s ``usage`` (the effective boxes, DEBUG overriding). Where the value is
applied to frames and reads is pinned in
``test_usage_visibility_channels.py``."""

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
from backend.schemas.users import UserUsageVisibilityRequest
from backend.services.admin_users import set_usage_boxes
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


async def _make_committed_user(sf, *, role: str) -> User:
    async with sf() as s:
        user = _new_user(role=role)
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _delete_committed(sf, *user_ids) -> None:
    async with sf() as s:
        await s.execute(delete(AdminAction).where(AdminAction.admin_user_id.in_(user_ids)))
        await s.execute(delete(User).where(User.id.in_(user_ids)))
        await s.commit()


async def _actions(sf, admin_id):
    async with sf() as s:
        return list(
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin_id,
                        AdminAction.action_type
                        == AdminActionType.USER_USAGE_VISIBILITY_CHANGED.value,
                    )
                )
            )
            .scalars()
            .all()
        )


def _boxes(model=False, tokens=False, cost=False) -> dict[str, bool]:
    return {"model": model, "tokens": tokens, "cost": cost}


async def _set_and_drain(actor, user_id, value: dict[str, bool]):
    before = asyncio.all_tasks()
    result = await set_usage_boxes(actor, user_id, UserUsageVisibilityRequest(**value))
    await asyncio.gather(*(asyncio.all_tasks() - before))
    return result


@pytest.mark.asyncio
async def test_every_box_defaults_to_off_for_every_new_user(db):
    admin = await _make_user(db, role="admin")
    employee = await _make_user(db, role="user")
    raw_id = uuid.uuid4()
    await db.execute(
        User.__table__.insert().values(
            id=raw_id, email=f"raw-{uuid.uuid4()}@test.local", display_name="Raw", role="user"
        )
    )
    rows = (
        await db.execute(
            select(User.usage_show_model, User.usage_show_tokens, User.usage_show_cost).where(
                User.id.in_([admin.id, employee.id, raw_id])
            )
        )
    ).all()
    assert [tuple(r) for r in rows] == [(False, False, False)] * 3


@pytest.mark.asyncio
async def test_set_persists_and_writes_the_audit_row(session_factory):
    admin = await _make_committed_user(session_factory, role="admin")
    target = await _make_committed_user(session_factory, role="user")
    try:
        result = await _set_and_drain(admin, target.id, _boxes(tokens=True))
        assert result.usage.model_dump() == _boxes(tokens=True)
        async with session_factory() as s:
            row = await s.get(User, target.id)
            assert (row.usage_show_model, row.usage_show_tokens, row.usage_show_cost) == (
                False,
                True,
                False,
            )
        rows = await _actions(session_factory, admin.id)
        assert len(rows) == 1
        assert rows[0].status == "confirmed"
        assert rows[0].tables_written == ["users"]
        assert rows[0].confirmed_payload == {
            "user_id": str(target.id),
            "email": target.email,
            "previous_usage": _boxes(),
            "usage": _boxes(tokens=True),
        }

        # Any combination is valid: Cost without Tokens, Model alone, ...
        await _set_and_drain(admin, target.id, _boxes(model=True, cost=True))
        rows = await _actions(session_factory, admin.id)
        pairs = [
            (r.confirmed_payload["previous_usage"], r.confirmed_payload["usage"]) for r in rows
        ]
        assert (_boxes(), _boxes(tokens=True)) in pairs
        assert (_boxes(tokens=True), _boxes(model=True, cost=True)) in pairs
        assert len(pairs) == 2
    finally:
        await _delete_committed(session_factory, admin.id, target.id)


@pytest.mark.asyncio
async def test_setting_the_current_boxes_writes_no_audit_row(session_factory):
    admin = await _make_committed_user(session_factory, role="admin")
    target = await _make_committed_user(session_factory, role="user")
    try:
        result = await _set_and_drain(admin, target.id, _boxes())
        assert result.usage.model_dump() == _boxes()
        assert await _actions(session_factory, admin.id) == []
    finally:
        await _delete_committed(session_factory, admin.id, target.id)


@pytest.mark.asyncio
async def test_unknown_user_raises_not_found(db):
    admin = await _make_user(db, role="admin")
    with pytest.raises(NotFoundError):
        await set_usage_boxes(
            admin, uuid.uuid4(), UserUsageVisibilityRequest(model=False, tokens=True, cost=False)
        )


@pytest.mark.asyncio
async def test_refuses_the_hidden_dev_seed_user(db, monkeypatch):
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    admin = await _make_user(db, role="admin")
    dev_user = await get_or_create_dev_admin(db)
    with pytest.raises(ConflictError) as err:
        await set_usage_boxes(
            admin, dev_user.id, UserUsageVisibilityRequest(model=False, tokens=True, cost=False)
        )
    # its own message, not the debug grant's
    assert "debug" not in str(err.value).lower()
    assert "usage" in str(err.value).lower()


def _app_as(user: User):
    app = create_app()

    async def _override_user():
        return make_actor(user, is_admin=None)

    app.dependency_overrides[get_current_user] = _override_user
    return app


@pytest.mark.asyncio
async def test_patch_sets_each_combination_and_lists_it(db):
    admin = await _make_user(db, role="admin")
    target = await _make_user(db, role="user")
    app = _app_as(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for value in (
            _boxes(tokens=True),
            _boxes(model=True, tokens=True, cost=True),
            _boxes(cost=True),
            _boxes(model=True),
            _boxes(),
        ):
            resp = await client.patch(f"/api/admin/users/{target.id}/usage-visibility", json=value)
            assert resp.status_code == 200, resp.text
            assert resp.json()["usage"] == value
            listed = await client.get("/api/admin/users", params={"search": target.email})
            assert [u["usage"] for u in listed.json()["items"]] == [value]
            fetched = await client.get(f"/api/admin/users/{target.id}")
            assert fetched.json()["usage"] == value
            assert fetched.json()["effective_access"]["usage"] == value


@pytest.mark.asyncio
async def test_patch_refuses_an_incomplete_or_malformed_body(db):
    admin = await _make_user(db, role="admin")
    app = _app_as(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for body in (
            {"usage_visibility": "tokens"},
            {"model": True, "tokens": True},
            {"model": "maybe", "tokens": True, "cost": True},
            {},
        ):
            resp = await client.patch(f"/api/admin/users/{admin.id}/usage-visibility", json=body)
            assert resp.status_code == 422, (body, resp.text)
    assert (await db.get(User, admin.id)).usage_show_tokens is False


@pytest.mark.asyncio
async def test_patch_is_admin_only_and_needs_auth(db):
    employee = await _make_user(db, role="user")
    app = _app_as(employee)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/users/{employee.id}/usage-visibility",
            json=_boxes(tokens=True),
        )
    assert resp.status_code == 403, resp.text
    assert (await db.get(User, employee.id)).usage_show_tokens is False

    anon = create_app()
    async with AsyncClient(transport=ASGITransport(app=anon), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/users/{uuid.uuid4()}/usage-visibility",
            json=_boxes(tokens=True),
        )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_patch_unknown_user_returns_404(db):
    admin = await _make_user(db, role="admin")
    app = _app_as(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/users/{uuid.uuid4()}/usage-visibility",
            json=_boxes(tokens=True),
        )
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_api_me_reports_the_effective_boxes_with_debug_overriding(db):
    user = await _make_user(db, role="user")
    app = _app_as(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/me")).json()["usage"] == _boxes()

        user.usage_show_tokens = True
        await db.flush()
        assert (await client.get("/api/me")).json()["usage"] == _boxes(tokens=True)

        user.debug_enabled = True
        await db.flush()
        assert (await client.get("/api/me")).json()["usage"] == _boxes(True, True, True)
