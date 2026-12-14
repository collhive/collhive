"""The global sandbox ceiling setting (decision
2026-10-14): ``system_config.environment_max_sandboxes_total``, admin-
editable through REST (``PATCH /api/admin/system/config``) and the Admin
Assistant's ``update_system_config`` — one shared validation
(``SystemConfigPatch``'s bounds and
``backend.services.system_config.validate_environment_max_sandboxes_total``)
— and read by the session reservation.
"""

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
from backend.services import environment_sessions
from backend.services import system_config as svc
from backend.services.errors import ValidationError
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_FIELD = "environment_max_sandboxes_total"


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
                    "ON CONFLICT (id) DO UPDATE SET environment_max_sandboxes_total = 20"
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
        await db.execute(text("SELECT environment_max_sandboxes_total FROM system_config"))
    ).scalar_one()


@pytest.mark.asyncio
async def test_the_service_sets_reads_and_leaves_it_on_null(db):
    actor = make_actor(await make_user(db, is_admin=True))
    assert (await svc.get_system_config()).environment_max_sandboxes_total == 20
    updated = await svc.update_system_config(actor, SystemConfigPatch(**{_FIELD: 7}))
    assert updated.environment_max_sandboxes_total == 7
    assert await environment_sessions.max_sandboxes_total() == 7
    # null = unchanged (never a NOT NULL violation)
    updated = await svc.update_system_config(actor, SystemConfigPatch(**{_FIELD: None}))
    assert updated.environment_max_sandboxes_total == 7
    # Another field's patch leaves it as is.
    await svc.update_system_config(actor, SystemConfigPatch(offline_mode=True))
    assert await _stored(db) == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, 1001, -1, True, 2.5, "ten"])
async def test_the_service_refuses_a_value_outside_1_to_1000(db, value):
    """The service checks it itself, whatever the caller built
    (``model_construct`` skips the model's own bounds)."""
    actor = make_actor(await make_user(db, is_admin=True))
    patch = SystemConfigPatch.model_construct(**{_FIELD: value})
    patch.__pydantic_fields_set__ = {_FIELD}
    with pytest.raises(ValidationError) as exc_info:
        await svc.update_system_config(actor, patch)
    assert exc_info.value.status_code == 422
    assert "from 1 to 1000" in str(exc_info.value)
    assert await _stored(db) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, 1001, "ten", 2.5])
async def test_rest_refuses_it_with_a_422(db, value):
    admin = await make_user(db, is_admin=True)
    async with _client(admin) as client:
        response = await client.patch("/api/admin/system/config", json={_FIELD: value})
    assert response.status_code == 422
    assert await _stored(db) == 20


@pytest.mark.asyncio
async def test_rest_sets_and_returns_it(db):
    admin = await make_user(db, is_admin=True)
    async with _client(admin) as client:
        response = await client.patch("/api/admin/system/config", json={_FIELD: 1000})
        assert response.status_code == 200
        assert response.json()[_FIELD] == 1000
        assert (await client.get("/api/admin/system/config")).json()[_FIELD] == 1000
    assert await _stored(db) == 1000


async def _tool(db, args):
    admin = await make_user(db, is_admin=True)
    tool = get_admin_tool("update_system_config")
    assert tool is not None
    before = asyncio.all_tasks()
    result = await run_admin_tool(
        tool,
        args,
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    return result


@pytest.mark.asyncio
async def test_the_admin_assistant_sets_it(db):
    result = await _tool(db, {_FIELD: 42})
    assert result.status == "success", result
    assert await _stored(db) == 42


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, 1001, "ten"])
async def test_the_admin_assistant_is_refused_the_same_way(db, value):
    result = await _tool(db, {_FIELD: value})
    assert result.status == "error"
    assert _FIELD in result.error
    assert await _stored(db) == 20


def test_the_admin_assistant_tool_describes_it():
    tool = get_admin_tool("update_system_config")
    assert tool is not None
    assert _FIELD in tool.description and "1 to 1000" in tool.description
