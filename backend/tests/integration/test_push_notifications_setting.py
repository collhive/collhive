"""The workspace switch ``system_config.push_notifications_enabled`` ("Phone and desktop
notifications", on by default): editable through REST and the Studio Assistant's
``update_system_config`` (one shared patch model), ``null`` leaves it, and every change is audited
with the new value."""

from __future__ import annotations

import asyncio
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.main import create_app
from backend.schemas.system_config import SystemConfigPatch
from backend.services import system_config as svc
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_FIELD = "push_notifications_enabled"


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            await session.execute(
                text(
                    "INSERT INTO system_config (id, platform_version) VALUES (1, 't') "
                    "ON CONFLICT (id) DO UPDATE SET push_notifications_enabled = true"
                )
            )
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


def _client(user) -> AsyncClient:
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=True)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _stored(db: AsyncSession) -> bool:
    return (
        await db.execute(text("SELECT push_notifications_enabled FROM system_config"))
    ).scalar_one()


@pytest.mark.asyncio
async def test_it_is_on_by_default_and_the_service_sets_it_and_leaves_it_on_null(db):
    actor = make_actor(await make_user(db, is_admin=True))
    assert (await svc.get_system_config()).push_notifications_enabled is True
    off = await svc.update_system_config(actor, SystemConfigPatch(**{_FIELD: False}))
    assert off.push_notifications_enabled is False
    # null = unchanged (never a NOT NULL violation), and another field's patch leaves it alone.
    await svc.update_system_config(actor, SystemConfigPatch(**{_FIELD: None}))
    await svc.update_system_config(actor, SystemConfigPatch(offline_mode=True))
    assert await _stored(db) is False


@pytest.mark.asyncio
async def test_rest_sets_and_returns_it_and_refuses_a_non_boolean(db):
    admin = await make_user(db, is_admin=True)
    async with _client(admin) as client:
        response = await client.patch("/api/admin/system/config", json={_FIELD: False})
        assert response.status_code == 200 and response.json()[_FIELD] is False
        assert (await client.get("/api/admin/system/config")).json()[_FIELD] is False
        assert (
            await client.patch("/api/admin/system/config", json={_FIELD: "maybe"})
        ).status_code == 422
    assert await _stored(db) is False


@pytest.mark.asyncio
async def test_the_admin_assistant_sets_it_and_describes_it(db):
    admin = await make_user(db, is_admin=True)
    tool = get_admin_tool("update_system_config")
    assert tool is not None and _FIELD in tool.description
    assert _FIELD in get_admin_tool("get_system_config").description
    before = asyncio.all_tasks()
    result = await run_admin_tool(
        tool,
        {_FIELD: False},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    assert result.status == "success", result
    assert await _stored(db) is False


@pytest.mark.asyncio
async def test_a_change_is_audited_with_the_new_value_even_when_it_is_false(db):
    recorded: list[dict] = []
    admin = await make_user(db, is_admin=True)
    with patch(
        "backend.services.system_config.write_admin_action",
        side_effect=lambda **kw: recorded.append(kw),
    ):
        async with _client(admin) as client:
            response = await client.patch("/api/admin/system/config", json={_FIELD: False})
    assert response.status_code == 200
    assert len(recorded) == 1
    assert recorded[0]["admin_user_id"] == admin.id
    assert recorded[0]["confirmed_payload"][_FIELD] is False
    assert recorded[0]["tables_written"] == ["system_config"]
