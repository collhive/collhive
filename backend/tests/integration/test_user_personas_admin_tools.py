"""User <-> persona connections through the Admin Control tools: ``list_user_personas`` (read-only),
``connect_user_persona`` / ``disconnect_user_persona`` (mutating, behind
the confirm gate), and ``update_persona`` accepting ``prompt``. Calls
``run_admin_tool`` directly — no LLM loop.

Helpers come from ``test_user_personas_service.py``.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.auth.dev import get_or_create_dev_admin
from backend.constants import ENV_DEV_AUTH_BYPASS
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.personas import Persona, UserPersona
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import (
    connect_rows,
    make_model,
    make_persona,
    make_user,
)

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


async def _drain() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _run(name: str, args: dict, admin, **kwargs):
    tool = get_admin_tool(name)
    assert tool is not None, name
    result = await run_admin_tool(
        tool,
        args,
        actor=make_actor(admin),
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        **kwargs,
    )
    await _drain()
    return result


async def _link_ids(db: AsyncSession, user_id) -> list:
    rows = await db.execute(select(UserPersona.persona_id).where(UserPersona.user_id == user_id))
    return list(rows.scalars().all())


def test_tools_are_registered_with_the_right_mutating_flags():
    assert get_admin_tool("list_user_personas").mutating is False
    assert get_admin_tool("connect_user_persona").mutating is True
    assert get_admin_tool("disconnect_user_persona").mutating is True


@pytest.mark.asyncio
async def test_connect_requires_confirmation_then_connects(db):
    admin = await make_user(db, is_admin=True)
    user = await make_user(db)
    persona = await make_persona(db, await make_model(db), name="Finance")
    args = {"user_id": str(user.id), "persona_id": str(persona.id)}

    blocked = await _run("connect_user_persona", args, admin, confirmed=False)
    assert blocked.status == "confirm_required"
    assert await _link_ids(db, user.id) == []

    async def _decline(tool, tool_args):
        return False

    declined = await _run("connect_user_persona", args, admin, confirm_cb=_decline)
    assert declined.status == "declined"
    assert await _link_ids(db, user.id) == []

    done = await _run("connect_user_persona", args, admin, confirmed=True)
    assert done.status == "success"
    assert done.payload.persona_id == persona.id
    assert await _link_ids(db, user.id) == [persona.id]


@pytest.mark.asyncio
async def test_list_and_disconnect(db):
    admin = await make_user(db, is_admin=True)
    user = await make_user(db)
    persona = await make_persona(db, await make_model(db), name="Legal")
    await connect_rows(db, user, persona)

    listed = await _run("list_user_personas", {"user_id": str(user.id)}, admin)
    assert listed.status == "success"
    assert [c.name for c in listed.payload] == ["Legal"]

    args = {"user_id": str(user.id), "persona_id": str(persona.id)}
    done = await _run("disconnect_user_persona", args, admin, confirmed=True)
    assert done.status == "success"
    assert done.payload == {
        "disconnected": True,
        "user_id": str(user.id),
        "persona_id": str(persona.id),
    }
    assert await _link_ids(db, user.id) == []

    again = await _run("disconnect_user_persona", args, admin, confirmed=True)
    assert again.status == "error"


@pytest.mark.asyncio
async def test_hidden_seed_user_is_a_clean_error_result(db, monkeypatch):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    seed = await get_or_create_dev_admin(db)
    admin = await make_user(db, is_admin=True)
    persona = await make_persona(db, await make_model(db))
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)

    result = await _run(
        "connect_user_persona",
        {"user_id": str(seed.id), "persona_id": str(persona.id)},
        admin,
        confirmed=True,
    )
    assert result.status == "error"
    assert await _link_ids(db, seed.id) == []


@pytest.mark.asyncio
async def test_update_persona_tool_accepts_prompt(db):
    admin = await make_user(db, is_admin=True)
    persona = await make_persona(db, await make_model(db), prompt="Old.")

    result = await _run(
        "update_persona",
        {"persona_id": str(persona.id), "prompt": "You are Ada."},
        admin,
        confirmed=True,
    )
    assert result.status == "success"
    assert result.payload.prompt == "You are Ada."
    await db.refresh(persona)
    assert (await db.get(Persona, persona.id)).prompt == "You are Ada."
