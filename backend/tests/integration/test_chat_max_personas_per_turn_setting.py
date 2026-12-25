"""The most personas that may answer one chat turn:
``system_config.chat_max_personas_per_turn``, admin-editable through REST
(``PATCH /api/admin/system/config``) and the Admin Assistant's
``update_system_config`` - one shared validation (``SystemConfigPatch``'s bounds
and ``backend.services.system_config.validate_chat_max_personas_per_turn``) -
and read by the chat turn when it decides whether another persona answers.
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
from backend.services import system_config as svc
from backend.services.errors import ValidationError
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_FIELD = "chat_max_personas_per_turn"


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
                    "ON CONFLICT (id) DO UPDATE SET chat_max_personas_per_turn = 3"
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
        await db.execute(text("SELECT chat_max_personas_per_turn FROM system_config"))
    ).scalar_one()


@pytest.mark.asyncio
async def test_the_service_sets_reads_and_leaves_it_on_null(db):
    actor = make_actor(await make_user(db, is_admin=True))
    assert (await svc.get_system_config()).chat_max_personas_per_turn == 3
    updated = await svc.update_system_config(actor, SystemConfigPatch(**{_FIELD: 7}))
    assert updated.chat_max_personas_per_turn == 7
    # null = unchanged (never a NOT NULL violation)
    updated = await svc.update_system_config(actor, SystemConfigPatch(**{_FIELD: None}))
    assert updated.chat_max_personas_per_turn == 7
    # Another field's patch leaves it as is.
    await svc.update_system_config(actor, SystemConfigPatch(offline_mode=True))
    assert await _stored(db) == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, 11, -1, True, 2.5, "ten"])
async def test_the_service_refuses_a_value_outside_1_to_10(db, value):
    """The service checks it itself, whatever the caller built
    (``model_construct`` skips the model's own bounds)."""
    actor = make_actor(await make_user(db, is_admin=True))
    patch = SystemConfigPatch.model_construct(**{_FIELD: value})
    patch.__pydantic_fields_set__ = {_FIELD}
    with pytest.raises(ValidationError) as exc_info:
        await svc.update_system_config(actor, patch)
    assert exc_info.value.status_code == 422
    assert "from 1 to 10" in str(exc_info.value)
    assert await _stored(db) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, 11, "ten", 2.5])
async def test_rest_refuses_it_with_a_422(db, value):
    admin = await make_user(db, is_admin=True)
    async with _client(admin) as client:
        response = await client.patch("/api/admin/system/config", json={_FIELD: value})
    assert response.status_code == 422
    assert await _stored(db) == 3


@pytest.mark.asyncio
async def test_rest_sets_and_returns_it(db):
    admin = await make_user(db, is_admin=True)
    async with _client(admin) as client:
        response = await client.patch("/api/admin/system/config", json={_FIELD: 10})
        assert response.status_code == 200
        assert response.json()[_FIELD] == 10
        assert (await client.get("/api/admin/system/config")).json()[_FIELD] == 10
    assert await _stored(db) == 10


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
    result = await _tool(db, {_FIELD: 9})
    assert result.status == "success", result
    assert await _stored(db) == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, 11, "ten"])
async def test_the_admin_assistant_is_refused_the_same_way(db, value):
    result = await _tool(db, {_FIELD: value})
    assert result.status == "error"
    assert _FIELD in result.error
    assert await _stored(db) == 3


def test_the_admin_assistant_tool_describes_it():
    tool = get_admin_tool("update_system_config")
    assert tool is not None
    assert _FIELD in tool.description and "1 to 10" in tool.description


@pytest.mark.asyncio
async def test_a_change_is_audited_with_the_new_value(db):
    from unittest.mock import patch

    recorded: list[dict] = []
    admin = await make_user(db, is_admin=True)
    with patch(
        "backend.services.system_config.write_admin_action",
        side_effect=lambda **kw: recorded.append(kw),
    ):
        async with _client(admin) as client:
            response = await client.patch("/api/admin/system/config", json={_FIELD: 7})
    assert response.status_code == 200
    assert len(recorded) == 1
    assert recorded[0]["admin_user_id"] == admin.id
    assert recorded[0]["confirmed_payload"][_FIELD] == 7
    assert recorded[0]["tables_written"] == ["system_config"]
