"""The rolling summary's settings and surfaces: the switch
(``summarise_older_messages``, on by default), the size cap
(``summary_max_tokens``, 2,000 by default, positive), the "Conversation summary"
model list (REST, the Admin Assistant's ``set_model_setting`` / ``update_system_config``,
the same shared validation as every model list), and what the employee reads:
the summary text endpoint (owner only) and the thread-line flag on the prompt."""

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
from backend.schemas.model_settings import ModelListModelEntry
from backend.schemas.system_config import SystemConfigPatch
from backend.services import system_config as svc
from backend.services._conversations_crypto import encrypt_message_content
from backend.services._conversations_persistence import (
    create_conversation,
    persist_assistant_message,
    persist_user_message,
)
from backend.services.errors import ValidationError
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_persona_model_resolution import _make_model, _make_provider
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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
                    "ON CONFLICT (id) DO UPDATE SET summary_max_tokens = 2000, "
                    "summarise_older_messages = true"
                )
            )
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


def _client(user, *, admin: bool) -> AsyncClient:
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=admin)

    app.dependency_overrides[get_current_user] = _override
    if admin:
        app.dependency_overrides[get_admin_user] = _override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _stored(db: AsyncSession, column: str):
    return (await db.execute(text(f"SELECT {column} FROM system_config"))).scalar_one()


# -- the switch and the cap -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_defaults_are_on_and_two_thousand_tokens(db):
    config = await svc.get_system_config()
    assert config.summarise_older_messages is True
    assert config.summary_max_tokens == 2000
    assert config.summary_models == []


@pytest.mark.asyncio
async def test_the_service_sets_both_and_leaves_them_on_null(db):
    actor = make_actor(await make_user(db, is_admin=True))
    updated = await svc.update_system_config(
        actor, SystemConfigPatch(summarise_older_messages=False, summary_max_tokens=500)
    )
    assert updated.summarise_older_messages is False and updated.summary_max_tokens == 500
    updated = await svc.update_system_config(
        actor, SystemConfigPatch(summarise_older_messages=None, summary_max_tokens=None)
    )
    assert updated.summarise_older_messages is False and updated.summary_max_tokens == 500
    await svc.update_system_config(actor, SystemConfigPatch(offline_mode=True))
    assert await _stored(db, "summary_max_tokens") == 500


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, -1, True, 2.5, "ten"])
async def test_the_service_refuses_a_non_positive_cap(db, value):
    actor = make_actor(await make_user(db, is_admin=True))
    patch = SystemConfigPatch.model_construct(summary_max_tokens=value)
    patch.__pydantic_fields_set__ = {"summary_max_tokens"}
    with pytest.raises(ValidationError) as exc_info:
        await svc.update_system_config(actor, patch)
    assert "greater than 0" in str(exc_info.value)
    assert await _stored(db, "summary_max_tokens") == 2000


@pytest.mark.asyncio
async def test_the_database_refuses_a_zero_cap(db):
    with pytest.raises(Exception, match="ck_system_config_summary_max_tokens"):
        async with db.begin_nested():
            await db.execute(text("UPDATE system_config SET summary_max_tokens = 0"))


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, -5, "ten", 2.5])
async def test_rest_refuses_a_bad_cap_with_a_422(db, value):
    admin = await make_user(db, is_admin=True)
    async with _client(admin, admin=True) as client:
        response = await client.patch(
            "/api/admin/system/config", json={"summary_max_tokens": value}
        )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_rest_sets_the_switch_the_cap_and_the_summary_list(db):
    admin = await make_user(db, is_admin=True)
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    async with _client(admin, admin=True) as client:
        response = await client.patch(
            "/api/admin/system/config",
            json={
                "summarise_older_messages": False,
                "summary_max_tokens": 1200,
                "summary_models": [{"model_id": str(model.id)}],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["summarise_older_messages"] is False and body["summary_max_tokens"] == 1200
        assert body["summary_models"] == [{"model_id": str(model.id)}]
        again = (await client.get("/api/admin/system/config")).json()
        assert again["summary_models"] == [{"model_id": str(model.id)}]


@pytest.mark.asyncio
async def test_the_summary_list_is_validated_like_every_model_list(db):
    actor = make_actor(await make_user(db, is_admin=True))
    with pytest.raises(ValidationError) as exc_info:
        await svc.update_system_config(
            actor, SystemConfigPatch(summary_models=[ModelListModelEntry(model_id=uuid.uuid4())])
        )
    assert exc_info.value.http_detail["setting"] == "summary_models"


# -- the Admin Assistant ------------------------------------------------------------------------


async def _tool(db, name, args, **kw):
    admin = await make_user(db, is_admin=True)
    tool = get_admin_tool(name)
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
async def test_the_assistant_sets_the_summary_model_list_on_its_own_tab(db):
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    result = await _tool(
        db,
        "set_model_setting",
        {"setting": "summary", "models": [{"model_id": str(model.id)}]},
        confirmed=True,
    )
    assert result.status == "success", result
    payload = result.payload
    route = payload["route"] if isinstance(payload, dict) else payload.route
    assert route == "/admin/models?tab=summary"
    assert [e.model_id for e in (await svc.get_system_config()).summary_models] == [model.id]


@pytest.mark.asyncio
async def test_the_assistant_sets_the_switch_and_the_cap(db):
    result = await _tool(
        db,
        "update_system_config",
        {"summarise_older_messages": False, "summary_max_tokens": 900},
        confirmed=True,
    )
    assert result.status == "success", result
    assert await _stored(db, "summary_max_tokens") == 900
    assert await _stored(db, "summarise_older_messages") is False
    blocked = await _tool(db, "update_system_config", {"summary_max_tokens": 5})
    assert blocked.status == "confirm_required"


@pytest.mark.asyncio
async def test_the_assistant_is_refused_a_bad_cap(db):
    result = await _tool(db, "update_system_config", {"summary_max_tokens": 0}, confirmed=True)
    assert result.status == "error"
    assert "summary_max_tokens" in result.error


def test_the_assistant_tools_describe_the_new_settings():
    tool = get_admin_tool("update_system_config")
    assert tool is not None
    assert "summarise_older_messages" in tool.description
    assert "summary_max_tokens" in tool.description
    assert "summary" in get_admin_tool("set_model_setting").description


# -- what the employee reads ------------------------------------------------------------


async def _conversation_with_summary(db, user, *, marker_user_sequence=3):
    conv = await create_conversation(db, user.id)
    await persist_user_message(db, conv, "first question")
    await persist_assistant_message(db, conv, "first answer")
    await persist_user_message(db, conv, "second question")
    await persist_assistant_message(db, conv, "second answer")
    conv.rolling_summary = await encrypt_message_content(
        db, "They asked about two things.", user.id
    )
    conv.summary_through_sequence = 2
    conv.summary_marker_sequence = marker_user_sequence
    await db.flush()
    return conv


@pytest.mark.asyncio
async def test_the_owner_reads_the_summary_text(db):
    user = await make_user(db)
    conv = await _conversation_with_summary(db, user)
    async with _client(user, admin=False) as client:
        response = await client.get(f"/api/conversations/{conv.id}/summary")
    assert response.status_code == 200, response.text
    assert response.json()["text"] == "They asked about two things."


@pytest.mark.asyncio
async def test_someone_else_cannot_read_it(db):
    owner = await make_user(db)
    other = await make_user(db)
    conv = await _conversation_with_summary(db, owner)
    async with _client(other, admin=False) as client:
        response = await client.get(f"/api/conversations/{conv.id}/summary")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_a_conversation_with_no_summary_is_a_404(db):
    user = await make_user(db)
    conv = await create_conversation(db, user.id)
    await persist_user_message(db, conv, "hello")
    async with _client(user, admin=False) as client:
        response = await client.get(f"/api/conversations/{conv.id}/summary")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_the_detail_flags_the_one_prompt_where_the_thread_line_goes(db):
    user = await make_user(db)
    conv = await _conversation_with_summary(db, user, marker_user_sequence=3)
    async with _client(user, admin=False) as client:
        detail = (await client.get(f"/api/conversations/{conv.id}")).json()
    flagged = [m["sequence"] for m in detail["messages"] if m["summary_note"]]
    assert flagged == [3]
    assert detail["summary_updated_at"] is None or isinstance(detail["summary_updated_at"], str)
    # The summary text is never part of the detail.
    assert "two things" not in str(detail)


@pytest.mark.asyncio
async def test_a_conversation_without_a_summary_flags_nothing(db):
    user = await make_user(db)
    conv = await create_conversation(db, user.id)
    await persist_user_message(db, conv, "hello")
    async with _client(user, admin=False) as client:
        detail = (await client.get(f"/api/conversations/{conv.id}")).json()
    assert not any(m["summary_note"] for m in detail["messages"])
    assert detail["summary_updated_at"] is None
