"""A manifest refresh that removes tools in use says so.

The refresh still replaces ``mcp_servers.capability_manifest``; the admin
refresh (``refresh_manifest``, and the admin assistant's
``refresh_mcp_server_manifest`` tool that returns the same result) reports
``removed_tools_in_use``, and the background refresher's write
(``write_refreshed_manifest``, driven by ``housekeeping._refresh_all_manifests``)
logs one WARNING per server. Both use
``backend.services._manifest_removals.removed_tools_in_use``.

A deny entry naming a removed tool counts as a use, like an allow entry:
``backend.rbac.profile_rules`` reports it as ``unresolvable_deny`` ("the
profile may now be weaker than intended").
"""

from __future__ import annotations

import logging
import os
import uuid
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend import housekeeping
from backend.admin_agent.tools.mcp_servers_write import (
    RefreshMcpServerManifestInput,
    refresh_mcp_server_manifest,
)
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.services import mcp_servers as mcp_servers_service
from backend.tests.fixtures.persona_access import (
    ensure_model_id,
    make_home_persona,
    make_persona,
    offer_skill,
    own_skill,
)
from backend.tests.fixtures.security_profiles import make_profile
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_SERVICE = "backend.services.mcp_servers"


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


def _manifest(*names: str) -> dict:
    return {"tools": [{"name": n} for n in names]}


async def _server(db: AsyncSession, manifest: dict | None) -> McpServer:
    server = McpServer(
        display_name=f"Catalogue Server {uuid.uuid4().hex[:8]}",
        base_url=f"https://mcp-{uuid4().hex[:8]}.example.com",
        capability_manifest=manifest,
    )
    db.add(server)
    await db.flush()
    return server


async def _skill(db: AsyncSession, server: McpServer, display_name: str, *tools: str) -> Skill:
    skill = Skill(name=f"skill-{uuid4().hex[:8]}", display_name=display_name, enabled=True)
    db.add(skill)
    await db.flush()
    for tool in tools:
        db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool=tool))
    await db.flush()
    return skill


async def _user(db: AsyncSession) -> User:
    user = User(
        email=f"user-{uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid4()}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _refresh(server: McpServer, new_manifest: dict):
    async def fake_fetch(base_url, **kwargs):
        return new_manifest

    with patch(f"{_SERVICE}.fetch_manifest", side_effect=fake_fetch):
        return await mcp_servers_service.refresh_manifest(server.id)


async def _stored_manifest(db: AsyncSession, server: McpServer) -> dict | None:
    server_id = server.id  # read before expire_all: an expired attribute lazy-loads
    db.expire_all()
    return (
        await db.execute(select(McpServer.capability_manifest).where(McpServer.id == server_id))
    ).scalar_one()


@pytest.mark.asyncio
async def test_refresh_reports_declared_allowed_and_denied_tools_but_not_unused_or_personal(db):
    server = await _server(
        db, _manifest("kept", "declared", "allowed", "denied", "unused", "personal_only")
    )
    shared = await _skill(db, server, "Shared Skill", "declared", "kept")
    other_shared = await _skill(db, server, "Another Shared Skill", "declared")
    # Offered by a shared persona: still a shared skill.
    await offer_skill(
        db, (await make_persona(db, model_id=await ensure_model_id(db))).id, shared.id
    )
    # A personal skill declaring a removed
    # tool — alone on "personal_only", and next to shared skills on "declared".
    owner = await _user(db)
    home = await make_home_persona(db, owner.id, model_id=await ensure_model_id(db))
    personal = await _skill(db, server, "My Personal Skill", "personal_only", "declared")
    await own_skill(db, personal, owner.id, home.id)
    allow_profile = await make_profile(
        db, name="Allow Profile", tools={(server.id, "allowed"): "allow"}
    )
    deny_profile = await make_profile(
        db,
        name="Deny Profile",
        tools={(server.id, "denied"): "deny", (server.id, "kept"): "deny"},
    )
    await db.commit()

    new_manifest = _manifest("kept")
    result = await _refresh(server, new_manifest)

    assert result.tool_count == 1
    assert [e.model_dump(mode="json") for e in result.removed_tools_in_use] == [
        {
            "mcp_tool": "allowed",
            "skills": [],
            "profiles": [
                {"profile_id": str(allow_profile.id), "name": "Allow Profile", "effect": "allow"}
            ],
        },
        {
            "mcp_tool": "declared",
            "skills": [
                {"skill_id": str(other_shared.id), "display_name": "Another Shared Skill"},
                {"skill_id": str(shared.id), "display_name": "Shared Skill"},
            ],
            "profiles": [],
        },
        {
            "mcp_tool": "denied",
            "skills": [],
            "profiles": [
                {"profile_id": str(deny_profile.id), "name": "Deny Profile", "effect": "deny"}
            ],
        },
    ]
    # A report, not a block: the manifest is replaced.
    assert await _stored_manifest(db, server) == new_manifest


@pytest.mark.asyncio
async def test_refresh_removing_only_unused_tools_reports_nothing(db):
    server = await _server(db, _manifest("kept", "unused"))
    await _skill(db, server, "Shared Skill", "kept")
    await db.commit()

    result = await _refresh(server, _manifest("kept"))

    assert result.removed_tools_in_use == []
    assert await _stored_manifest(db, server) == _manifest("kept")


@pytest.mark.asyncio
async def test_first_fetch_reports_nothing(db):
    server = await _server(db, None)
    await _skill(db, server, "Shared Skill", "declared_before_any_fetch")
    await db.commit()

    result = await _refresh(server, _manifest("other"))

    assert result.removed_tools_in_use == []


@pytest.mark.asyncio
async def test_admin_assistant_tool_returns_the_same_report(db):
    server = await _server(db, _manifest("declared"))
    skill = await _skill(db, server, "Shared Skill", "declared")
    admin = await _user(db)
    await db.commit()

    async def fake_fetch(base_url, **kwargs):
        return _manifest()

    with patch(f"{_SERVICE}.fetch_manifest", side_effect=fake_fetch):
        result = await refresh_mcp_server_manifest(
            RefreshMcpServerManifestInput(server_id=server.id), actor=make_actor(admin)
        )

    [entry] = result.removed_tools_in_use
    assert entry.mcp_tool == "declared"
    assert [s.skill_id for s in entry.skills] == [skill.id]


# ---------------------------------------------------------------------------
# The 24 h background refresher
# ---------------------------------------------------------------------------


async def _run_refresher(server: McpServer, new_manifest: dict, caplog) -> list[str]:
    async def fake_fetch(base_url, **kwargs):
        if base_url != server.base_url:
            raise RuntimeError("not this test's server")
        return new_manifest

    with (
        caplog.at_level(logging.WARNING),
        patch("backend.housekeeping.fetch_manifest", side_effect=fake_fetch),
    ):
        await housekeeping._refresh_all_manifests()
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "removed tools still in use" in r.getMessage()
    ]


@pytest.mark.asyncio
async def test_background_refresher_logs_one_warning_naming_the_removed_tools(db, caplog):
    server = await _server(db, _manifest("kept", "declared", "denied", "unused"))
    await _skill(db, server, "Shared Skill", "declared")
    await make_profile(db, name="Deny Profile", tools={(server.id, "denied"): "deny"})
    await db.commit()

    warnings = await _run_refresher(server, _manifest("kept"), caplog)

    assert len(warnings) == 1
    [message] = warnings
    assert server.display_name in message
    assert "'declared' (used by skill 'Shared Skill')" in message
    assert "'denied' (used by profile 'Deny Profile' (deny))" in message
    assert "unused" not in message
    assert await _stored_manifest(db, server) == _manifest("kept")


@pytest.mark.asyncio
async def test_background_refresher_logs_nothing_when_no_tool_in_use_was_removed(db, caplog):
    server = await _server(db, _manifest("kept", "unused"))
    await _skill(db, server, "Shared Skill", "kept")
    await db.commit()

    warnings = await _run_refresher(server, _manifest("kept"), caplog)

    assert warnings == []
    assert await _stored_manifest(db, server) == _manifest("kept")


@pytest.mark.asyncio
async def test_uses_on_another_server_of_a_same_named_tool_are_not_reported(db):
    """Only this server's skill_tools and security_profile_tools rows count:
    another server offering a tool of the SAME name, declared by its own
    skill and named by a profile entry for THAT server, is not reported."""
    server = await _server(db, _manifest("kept", "search"))
    other = await _server(db, _manifest("search"))
    here = await _skill(db, server, "Here Skill", "search")
    await _skill(db, other, "Other Server Skill", "search")
    here_profile = await make_profile(
        db, name="Here Profile", tools={(server.id, "search"): "allow"}
    )
    await make_profile(db, name="Other Server Profile", tools={(other.id, "search"): "deny"})
    await db.commit()

    result = await _refresh(server, _manifest("kept"))

    [entry] = result.removed_tools_in_use
    assert entry.mcp_tool == "search"
    assert [s.skill_id for s in entry.skills] == [here.id]
    assert [p.profile_id for p in entry.profiles] == [here_profile.id]
