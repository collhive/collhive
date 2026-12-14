"""The conversation-history cost cap: ``system_config.history_max_tokens``,
admin-editable through REST (``PATCH /api/admin/system/config``) and the Admin
Assistant's ``update_system_config`` (behind the confirm gate like every
mutating tool) - one shared validation (``SystemConfigPatch``'s bound and
``backend.services.system_config.validate_history_max_tokens``): it must be
positive."""

from __future__ import annotations

import asyncio
import os
import uuid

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
from backend.services.errors import ValidationError
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_FIELD = "history_max_tokens"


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
                    "ON CONFLICT (id) DO UPDATE SET history_max_tokens = 16000"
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


async def _stored(db: AsyncSession) -> int:
    return (
        await db.execute(text("SELECT chat_user_running_turns_limit FROM system_config"))
    ).scalar_one()


async def _stored(db: AsyncSession) -> int:
    return (await db.execute(text("SELECT history_max_tokens FROM system_config"))).scalar_one()


@pytest.mark.asyncio
async def test_the_service_sets_reads_and_leaves_it_on_null(db):
    actor = make_actor(await make_user(db, is_admin=True))
    assert (await svc.get_system_config()).history_max_tokens == 16000
    updated = await svc.update_system_config(actor, SystemConfigPatch(**{_FIELD: 30000}))
    assert updated.history_max_tokens == 30000
    updated = await svc.update_system_config(actor, SystemConfigPatch(**{_FIELD: None}))
    assert updated.history_max_tokens == 30000
    await svc.update_system_config(actor, SystemConfigPatch(offline_mode=True))
    assert await _stored(db) == 30000


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, -1, True, 2.5, "ten"])
async def test_the_service_refuses_a_non_positive_or_non_integer_value(db, value):
    actor = make_actor(await make_user(db, is_admin=True))
    patch = SystemConfigPatch.model_construct(**{_FIELD: value})
    patch.__pydantic_fields_set__ = {_FIELD}
    with pytest.raises(ValidationError) as exc_info:
        await svc.update_system_config(actor, patch)
    assert exc_info.value.status_code == 422
    assert "greater than 0" in str(exc_info.value)
    assert await _stored(db) == 16000


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, -5, "ten", 2.5])
async def test_rest_refuses_it_with_a_422(db, value):
    admin = await make_user(db, is_admin=True)
    async with _client(admin) as client:
        response = await client.patch("/api/admin/system/config", json={_FIELD: value})
    assert response.status_code == 422
    assert await _stored(db) == 16000


@pytest.mark.asyncio
async def test_rest_sets_and_returns_it(db):
    admin = await make_user(db, is_admin=True)
    async with _client(admin) as client:
        response = await client.patch("/api/admin/system/config", json={_FIELD: 1})
        assert response.status_code == 200
        assert response.json()[_FIELD] == 1
        assert (await client.get("/api/admin/system/config")).json()[_FIELD] == 1
    assert await _stored(db) == 1


async def _tool(db, args, **kw):
    admin = await make_user(db, is_admin=True)
    tool = get_admin_tool("update_system_config")
    assert tool is not None
    before = asyncio.all_tasks()
    result = await run_admin_tool(
        tool, args, actor=admin, audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()), **kw
    )
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    return result


@pytest.mark.asyncio
async def test_the_admin_assistant_sets_it(db):
    result = await _tool(db, {_FIELD: 42000}, confirmed=True)
    assert result.status == "success", result
    assert await _stored(db) == 42000


@pytest.mark.asyncio
async def test_the_admin_assistants_write_goes_through_the_confirm_gate(db):
    blocked = await _tool(db, {_FIELD: 42000})
    assert blocked.status == "confirm_required"
    assert await _stored(db) == 16000

    async def decline(tool, args):
        return False

    declined = await _tool(db, {_FIELD: 42000}, confirm_cb=decline)
    assert declined.status != "success"
    assert await _stored(db) == 16000

    async def approve(tool, args):
        return True

    approved = await _tool(db, {_FIELD: 42000}, confirm_cb=approve)
    assert approved.status == "success"
    assert await _stored(db) == 42000


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, -3, "ten"])
async def test_the_admin_assistant_is_refused_the_same_way(db, value):
    result = await _tool(db, {_FIELD: value}, confirmed=True)
    assert result.status == "error"
    assert _FIELD in result.error
    assert await _stored(db) == 16000


@pytest.mark.asyncio
async def test_the_admin_assistant_reads_it(db):
    admin = await make_user(db, is_admin=True)
    tool = get_admin_tool("get_system_config")
    assert tool is not None
    result = await run_admin_tool(
        tool, {}, actor=admin, audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    )
    assert result.status == "success"
    payload = result.payload
    value = payload[_FIELD] if isinstance(payload, dict) else getattr(payload, _FIELD)
    assert value == 16000


def test_the_admin_assistant_tool_describes_it():
    tool = get_admin_tool("update_system_config")
    assert tool is not None
    assert _FIELD in tool.description
