"""Security profiles through the Admin Control tools: ``list_security_profiles`` /
``get_security_profile`` /
``list_user_profile_warnings`` (read-only) and
``create``/``update``/``delete_security_profile`` +
``set_user_security_profile`` (mutating, behind the confirm gate). Calls
``run_admin_tool`` directly — no LLM loop.

Also pins that admin-control tools are NOT gated by the calling admin's own
security profile: a profile narrows the admin's chat and automations (MCP
tools reached through personas), never the admin portal's own tools.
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
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.identity import User
from backend.db.models.security_profiles import SecurityProfile
from backend.tests.fixtures.security_profiles import assign_profile
from backend.tests.integration.conftest import _current_test_session, make_actor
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


async def _names(db: AsyncSession) -> list[str]:
    return list((await db.execute(select(SecurityProfile.name))).scalars().all())


def test_tools_are_registered_with_the_right_mutating_flags():
    for name in ("list_security_profiles", "get_security_profile", "list_user_profile_warnings"):
        assert get_admin_tool(name).mutating is False, name
    for name in (
        "create_security_profile",
        "update_security_profile",
        "delete_security_profile",
        "set_user_security_profile",
    ):
        assert get_admin_tool(name).mutating is True, name


@pytest.mark.asyncio
async def test_create_requires_confirmation_then_creates(db):
    admin = await make_user(db, is_admin=True)
    args = {"name": "Contractors", "chat_policy_override": True, "chat_policy_enabled": False}

    blocked = await _run("create_security_profile", args, admin, confirmed=False)
    assert blocked.status == "confirm_required"
    assert "Contractors" not in await _names(db)

    async def _decline(tool, tool_args):
        return False

    declined = await _run("create_security_profile", args, admin, confirm_cb=_decline)
    assert declined.status == "declined"
    assert "Contractors" not in await _names(db)

    done = await _run("create_security_profile", args, admin, confirmed=True)
    assert done.status == "success"
    assert done.payload.name == "Contractors"
    assert done.payload.chat_policy_override is True
    assert "Contractors" in await _names(db)


@pytest.mark.asyncio
async def test_update_get_list_assign_warnings_and_delete(db):
    admin = await make_user(db, is_admin=True)
    user = await make_user(db)
    created = await _run("create_security_profile", {"name": "Interns"}, admin, confirmed=True)
    pid = str(created.payload.id)

    updated = await _run(
        "update_security_profile",
        {"profile_id": pid, "description": "Summer"},
        admin,
        confirmed=True,
    )
    assert updated.status == "success"
    assert updated.payload.description == "Summer"
    assert updated.payload.name == "Interns"

    got = await _run("get_security_profile", {"profile_id": pid}, admin)
    assert got.status == "success" and got.payload.description == "Summer"
    listed = await _run("list_security_profiles", {}, admin)
    assert "Interns" in [p.name for p in listed.payload]

    assigned = await _run(
        "set_user_security_profile",
        {"user_id": str(user.id), "security_profile_id": pid},
        admin,
        confirmed=True,
    )
    assert assigned.status == "success"
    assert assigned.payload == {"user_id": str(user.id), "security_profile_id": pid}
    refreshed = (
        await db.execute(select(User.security_profile_id).where(User.id == user.id))
    ).scalar_one()
    assert str(refreshed) == pid

    warnings = await _run("list_user_profile_warnings", {"user_id": str(user.id)}, admin)
    assert warnings.status == "success" and warnings.payload == []

    gone = await _run("delete_security_profile", {"profile_id": pid}, admin, confirmed=True)
    assert gone.status == "success"
    assert gone.payload == {"deleted": True, "profile_id": pid}
    again = await _run("delete_security_profile", {"profile_id": pid}, admin, confirmed=True)
    assert again.status == "error"


@pytest.mark.asyncio
async def test_an_admins_own_profile_never_gates_admin_control_tools(db):
    """An admin whose profile denies every server (a server allow list
    naming a server nothing uses) still runs the assistant's admin-control
    tools — they are not MCP tools and no profile gates them."""
    from backend.db.models.configuration import McpServer

    admin = await make_user(db, is_admin=True)
    stub = McpServer(display_name=f"Stub {uuid.uuid4().hex[:8]}", base_url="https://x")
    db.add(stub)
    await db.flush()
    await assign_profile(db, admin.id, name="Lockdown", servers={stub.id: "allow"})
    listed = await _run("list_security_profiles", {}, admin)
    assert listed.status == "success"
    created = await _run(
        "create_security_profile", {"name": "Made by locked admin"}, admin, confirmed=True
    )
    assert created.status == "success"
