"""Security profiles against manifest drift.

Tool entries name a tool by (server, manifest name), and manifests move.
The rules, all computed at read time from the CURRENT manifest (nothing is
stored):

  - an ALLOW list is strict: a tool matches an allow entry only while it is
    in the server's current manifest — a new or renamed tool is denied
    until an admin adds it, and an entry whose tool left the manifest
    allows nothing (flagged ``allow_not_in_manifest``);
  - a DENY entry whose tool is no longer in the manifest matches nothing
    the server offers (inert — a renamed tool is NOT denied by the old
    name) and is flagged ``unresolvable_deny``; it still applies by name if
    the tool comes back.

Each test simulates a manifest refresh by rewriting the native server's
``capability_manifest`` (what ``refresh_manifest`` writes) and re-reads
through the real gate (``backend.rbac.enforce.check_access``).
"""

from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.rbac.enforce import check_access, get_profile_rules
from backend.rbac.profile_rules import ProfileWarning
from backend.tests.fixtures.persona_access import connect, make_persona, offer_skill
from backend.tests.fixtures.security_profiles import assign_profile
from backend.tests.integration.conftest import _current_test_session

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


async def _server(db: AsyncSession, tools: list[str]) -> McpServer:
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
        capability_manifest={"tools": [{"name": t} for t in tools]},
    )
    db.add(server)
    await db.flush()
    return server


async def _refresh(db: AsyncSession, server: McpServer, tools: list[str]) -> None:
    """What a manifest refresh writes — through a plain UPDATE, so nothing
    in the session's identity map is trusted by the gate."""
    await db.execute(
        update(McpServer)
        .where(McpServer.id == server.id)
        .values(capability_manifest={"tools": [{"name": t} for t in tools]})
    )
    await db.flush()


async def _setup(db: AsyncSession):
    """A user whose persona offers one skill declaring S.{a1,a2,a3,a1v2}
    and T.{t1,t2,t3,t1v2}; S's manifest is {a1, a2}, T's is {t1, t2}. The
    profile allow-lists a1 on S and denies t1 on T."""
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="M")
    db.add(model)
    await db.flush()
    persona = await make_persona(db, model_id=model.id)
    s = await _server(db, ["a1", "a2"])
    t = await _server(db, ["t1", "t2"])
    skill = Skill(name=f"drift-{uuid.uuid4()}", display_name="Drift")
    db.add(skill)
    await db.flush()
    for server, tool in (
        (s, "a1"),
        (s, "a2"),
        (s, "a3"),
        (s, "a1v2"),
        (t, "t1"),
        (t, "t2"),
        (t, "t3"),
        (t, "t1v2"),
    ):
        db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool=tool))
    await db.flush()
    await offer_skill(db, persona.id, skill.id)
    await db.flush()
    user = User(
        email=f"u-{uuid.uuid4()}@test.local",
        display_name="U",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    await connect(db, user.id, persona.id)
    await assign_profile(
        db,
        user.id,
        name="Drifty",
        tools={(s.id, "a1"): "allow", (t.id, "t1"): "deny"},
    )

    async def allowed(server: McpServer, tool: str) -> bool:
        return (await check_access(user.id, skill.id, db, tools=[(server.id, tool)])).allowed

    async def warnings() -> list[ProfileWarning]:
        rules = await get_profile_rules(user.id, db)
        assert rules is not None
        return rules.warnings()

    return s, t, allowed, warnings


@pytest.mark.asyncio
async def test_before_any_refresh(db):
    s, t, allowed, warnings = await _setup(db)
    assert await allowed(s, "a1") is True
    assert await allowed(s, "a2") is False  # not on S's allow list
    assert await allowed(t, "t1") is False  # denied
    assert await allowed(t, "t2") is True
    assert await warnings() == []


@pytest.mark.asyncio
async def test_addition_new_tool_is_denied_under_an_allow_list_and_free_elsewhere(db):
    s, t, allowed, warnings = await _setup(db)
    await _refresh(db, s, ["a1", "a2", "a3"])
    await _refresh(db, t, ["t1", "t2", "t3"])
    assert await allowed(s, "a3") is False  # strict: new, not on the list
    assert await allowed(s, "a1") is True
    assert await allowed(t, "t3") is True  # no allow list on T
    assert await warnings() == []


@pytest.mark.asyncio
async def test_rename_allow_entry_allows_nothing_and_deny_entry_goes_inert(db):
    s, t, allowed, warnings = await _setup(db)
    await _refresh(db, s, ["a1v2", "a2"])
    await _refresh(db, t, ["t1v2", "t2"])
    # S: the old name is no longer in the manifest — the allow entry allows
    # nothing; the new name is not on the list.
    assert await allowed(s, "a1") is False
    assert await allowed(s, "a1v2") is False
    # T: the deny entry matched "t1"; the renamed tool is not denied by it.
    assert await allowed(t, "t1v2") is True
    kinds = {(w.kind, w.mcp_server_id, w.mcp_tool) for w in await warnings()}
    assert kinds == {
        ("allow_not_in_manifest", s.id, "a1"),
        ("unresolvable_deny", t.id, "t1"),
    }


@pytest.mark.asyncio
async def test_removal_flags_both_entries_and_a_returning_tool_is_denied_again(db):
    s, t, allowed, warnings = await _setup(db)
    await _refresh(db, s, ["a2"])
    await _refresh(db, t, ["t2"])
    assert await allowed(s, "a1") is False
    kinds = [w.kind for w in await warnings()]
    assert kinds == ["unresolvable_deny", "allow_not_in_manifest"]
    # A deny entry is applied by name even while inert — never widened by a
    # stale manifest (the dispatch-time manifest guard may still find the
    # tool on a live refresh).
    assert await allowed(t, "t1") is False
    await _refresh(db, t, ["t1", "t2"])
    assert await allowed(t, "t1") is False
    assert [w.kind for w in await warnings()] == ["allow_not_in_manifest"]


@pytest.mark.asyncio
async def test_a_server_with_no_manifest_yet_allows_nothing_on_its_allow_list(db):
    """No cached manifest (``capability_manifest`` NULL — dispatch would
    proceed optimistically): an allow entry is still strict."""
    s, _t, allowed, warnings = await _setup(db)
    await db.execute(update(McpServer).where(McpServer.id == s.id).values(capability_manifest=None))
    await db.flush()
    assert await allowed(s, "a1") is False
    assert ("allow_not_in_manifest", "a1") in {(w.kind, w.mcp_tool) for w in await warnings()}
