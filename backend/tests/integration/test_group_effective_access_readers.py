"""Every access reader honours group membership.

A persona connected only through a group counts exactly like a direct connection, a group's
security profile applies when the user has none of their own, and DEBUG / Show usage come from
the user or any of their groups. Each test also pins the no-group baseline. Leaving a group
takes effect on the very next call (nothing is cached or copied onto the user).
"""

import os
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.automations import Automation
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.groups import Group, GroupMember, GroupPersona
from backend.db.models.identity import User
from backend.db.models.personas import PersonaAutomation
from backend.rbac.enforce import (
    check_tool_access,
    get_accessible_skills,
    get_connected_personas,
)
from backend.services import _automation_ai_step as ai_step_reader
from backend.services import _chat_policy, _persona_scope, _rbac_enforce, _supervisor
from backend.services import _group_subagent as group_subagent
from backend.services import automation_blueprints as blueprints_service
from backend.services import me as me_service
from backend.services import personas as personas_service
from backend.services._persona_scope import blueprints_offered_to, persona_reach
from backend.services.actor import Actor
from backend.services.effective_access import effective_flags
from backend.services.usage_boxes import NO_USAGE, UsageBoxes
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    conversation_selecting,
    ensure_model_id,
    make_persona,
    make_personal_skill,
    offer_skill,
)
from backend.tests.fixtures.security_profiles import assign, make_profile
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


async def _user(db: AsyncSession) -> User:
    user = User(
        email=f"u-{uuid.uuid4()}@test.local",
        display_name="U",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


_precedence = iter(range(1000, 10**6))


async def _group(db: AsyncSession, *, personas=(), members=(), **settings) -> Group:
    group = Group(
        name=f"g-{uuid.uuid4().hex[:10]}", profile_precedence=next(_precedence), **settings
    )
    db.add(group)
    await db.flush()
    for persona_id in personas:
        db.add(GroupPersona(group_id=group.id, persona_id=persona_id))
    for user in members:
        db.add(GroupMember(group_id=group.id, user_id=user.id))
    await db.flush()
    return group


async def _leave(db: AsyncSession, group: Group, user: User) -> None:
    await db.execute(
        sa.delete(GroupMember).where(
            GroupMember.group_id == group.id, GroupMember.user_id == user.id
        )
    )
    await db.flush()


async def _server(db: AsyncSession) -> McpServer:
    server = McpServer(
        display_name=f"S {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example",
        auth_type="none",
        capability_manifest={"tools": [{"name": "t1", "inputSchema": {"type": "object"}}]},
    )
    db.add(server)
    await db.flush()
    return server


@pytest.mark.asyncio
async def test_tool_access_through_a_group_persona_ends_when_the_user_leaves(db):
    user, other = await _user(db), await _user(db)
    server = await _server(db)
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    await attach_server(db, persona.id, server.id, None)
    group = await _group(db, personas=[persona.id], members=[user])

    assert await check_tool_access(user.id, persona.id, (server.id, "t1"), db)
    # No group, no direct connection: refused (the baseline).
    assert not await check_tool_access(other.id, persona.id, (server.id, "t1"), db)

    await _leave(db, group, user)
    denied = await check_tool_access(user.id, persona.id, (server.id, "t1"), db)
    assert not denied and denied.denied_by == "persona"


@pytest.mark.asyncio
async def test_picker_and_skill_listing_include_group_personas(db):
    user, other = await _user(db), await _user(db)
    direct = await make_persona(db, model_id=await ensure_model_id(db))
    via_group = await make_persona(db, model_id=await ensure_model_id(db))
    skill_server = await _server(db)
    skill = Skill(name=f"s-{uuid.uuid4().hex[:8]}", display_name="S")
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=skill_server.id, mcp_tool="t1"))
    await db.flush()
    await offer_skill(db, via_group.id, skill.id)
    await connect(db, user.id, direct.id)
    await _group(db, personas=[via_group.id, direct.id], members=[user])

    picked = [p.id for p in await get_connected_personas(user.id, db)]
    assert sorted(picked) == sorted([direct.id, via_group.id])  # once each
    assert skill.id in {s.id for s in await get_accessible_skills(user.id, db)}
    assert await get_connected_personas(other.id, db) == []
    assert skill.id not in {s.id for s in await get_accessible_skills(other.id, db)}


@pytest.mark.asyncio
async def test_blueprints_and_own_automation_reach_follow_group_personas(db):
    user, other = await _user(db), await _user(db)
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    await _group(db, personas=[persona.id], members=[user])
    blueprint = Automation(user_id=None, display_name="bp")
    db.add(blueprint)
    await db.flush()
    db.add(PersonaAutomation(persona_id=persona.id, automation_id=blueprint.id))
    await db.flush()

    assert blueprint.id in set((await db.execute(blueprints_offered_to(user.id))).scalars())
    assert blueprint.id not in set((await db.execute(blueprints_offered_to(other.id))).scalars())
    assert (await persona_reach(db, user.id, [persona.id]))[persona.id][1] is True
    assert (await persona_reach(db, other.id, [persona.id]))[persona.id][1] is False


@pytest.mark.asyncio
async def test_group_profile_applies_without_a_direct_one_and_direct_wins(db):
    user = await _user(db)
    server = await _server(db)
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    await attach_server(db, persona.id, server.id, None)
    await connect(db, user.id, persona.id)
    deny = await make_profile(db, tools={(server.id, "t1"): "deny"})
    harmless = await make_profile(db)
    group = await _group(db, members=[user], security_profile_id=deny.id)

    denied = await check_tool_access(user.id, persona.id, (server.id, "t1"), db)
    assert not denied and denied.denied_by == "profile"
    assert (await _chat_policy.get_user_security_profile(db, user.id)).id == deny.id

    await assign(db, user.id, harmless.id)  # the direct profile wins over the group's
    assert await check_tool_access(user.id, persona.id, (server.id, "t1"), db)
    assert (await _chat_policy.get_user_security_profile(db, user.id)).id == harmless.id

    await assign(db, user.id, None)
    await _leave(db, group, user)  # the baseline: no group, no profile
    assert await check_tool_access(user.id, persona.id, (server.id, "t1"), db)
    assert await _chat_policy.get_user_security_profile(db, user.id) is None


@pytest.mark.asyncio
async def test_debug_and_usage_are_granted_by_a_group_only(db, monkeypatch):
    user, plain = await _user(db), await _user(db)
    await _group(
        db, members=[user], debug_enabled=True, usage_show_tokens=True, usage_show_cost=True
    )

    flags = await effective_flags(db, user)
    assert flags.debug is True and flags.usage == UsageBoxes(tokens=True, cost=True)
    actor = await Actor.for_user(db, user)
    assert actor.debug_enabled is True and actor.usage == UsageBoxes(tokens=True, cost=True)
    assert actor.role == "user"

    plain_flags = await effective_flags(db, plain)
    assert plain_flags.debug is False and plain_flags.usage == NO_USAGE

    profile = await me_service.touch_last_seen_and_get_profile(user.id)
    assert profile.debug_enabled is True and profile.usage == UsageBoxes(tokens=True, cost=True)
    assert (await me_service.touch_last_seen_and_get_profile(plain.id)).debug_enabled is False


@pytest.mark.asyncio
async def test_usage_takes_the_most_permissive_of_direct_and_groups_per_box(db):
    user = await _user(db)
    user.usage_show_tokens = True
    await db.flush()
    await _group(db, members=[user])
    assert (await effective_flags(db, user)).usage == UsageBoxes(tokens=True)
    await _group(db, members=[user], usage_show_cost=True)
    assert (await effective_flags(db, user)).usage == UsageBoxes(tokens=True, cost=True)
    await _group(db, members=[user], usage_show_model=True)
    assert (await effective_flags(db, user)).usage == UsageBoxes(model=True, tokens=True, cost=True)


@pytest.mark.asyncio
async def test_persona_user_count_counts_distinct_users_direct_or_through_a_group(db):
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    both, group_only, direct_only = await _user(db), await _user(db), await _user(db)
    await connect(db, both.id, persona.id)
    await connect(db, direct_only.id, persona.id)
    await _group(db, personas=[persona.id], members=[both, group_only])

    counts = await personas_service._connected_user_counts(db, [persona.id])
    assert counts[persona.id] == 3


# --- one through-a-group assertion per reader (each fails if that reader goes direct-only) ---


@pytest.mark.asyncio
async def test_supervisor_live_selection_counts_a_group_persona(db):
    user, other = await _user(db), await _user(db)
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    await _group(db, personas=[persona.id], members=[user])
    for owner in (user, other):
        conv = await conversation_selecting(db, owner.id, persona.id)
        live = await _supervisor.live_selection(db, conv.id, owner.id)
        assert [p.id for p in live] == ([persona.id] if owner is user else [])


@pytest.mark.asyncio
async def test_connected_persona_servers_include_a_group_personas_server(db):
    user, other = await _user(db), await _user(db)
    server = await _server(db)
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    await attach_server(db, persona.id, server.id, None)
    await _group(db, personas=[persona.id], members=[user])
    assert await _rbac_enforce.connected_persona_servers(db, user.id) == [(server.id, None)]
    assert await _rbac_enforce.connected_persona_servers(db, other.id) == []


@pytest.mark.asyncio
async def test_declaring_shared_skills_counts_a_group_persona(db):
    user, other = await _user(db), await _user(db)
    server = await _server(db)
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    skill = Skill(name=f"s-{uuid.uuid4().hex[:8]}", display_name="S")
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t1"))
    await offer_skill(db, persona.id, skill.id)
    await _group(db, personas=[persona.id], members=[user])
    got = await group_subagent.declaring_shared_skills(db, user.id, server.id, "t1")
    assert [s.id for s in got] == [skill.id]
    assert await group_subagent.declaring_shared_skills(db, other.id, server.id, "t1") == []


@pytest.mark.asyncio
async def test_pinned_skill_gate_input_sees_a_group_persona_shared_and_personal(db):
    user, other = await _user(db), await _user(db)
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    shared = Skill(name=f"s-{uuid.uuid4().hex[:8]}", display_name="S")
    db.add(shared)
    await db.flush()
    await offer_skill(db, persona.id, shared.id)
    personal = await make_personal_skill(db, user.id, persona.id)
    await _group(db, personas=[persona.id], members=[user])

    async def offered(skill_id, who):
        rows = await ai_step_reader.connected_personas_offering_skill(db, who.id, skill_id)
        return [r.id for r in rows]

    assert await offered(shared.id, user) == [persona.id]
    assert await offered(shared.id, other) == []
    assert await offered(personal.id, user) == [persona.id]  # the personal-skill query
    assert await offered(personal.id, other) == []


@pytest.mark.asyncio
async def test_first_usable_persona_counts_a_group_persona(db):
    user, other = await _user(db), await _user(db)
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    await _group(db, personas=[persona.id], members=[user])
    assert (await _persona_scope.first_usable_persona(db, user.id))[0] == persona.id
    assert await _persona_scope.first_usable_persona(db, other.id) is None
    assert (await ai_step_reader.first_usable_persona(db, user.id))[0] == persona.id


@pytest.mark.asyncio
async def test_blueprint_run_personas_and_first_offering_personas_count_a_group(db):
    user, other = await _user(db), await _user(db)
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    blueprint = Automation(user_id=None, display_name="bp")
    db.add(blueprint)
    skill = Skill(name=f"s-{uuid.uuid4().hex[:8]}", display_name="S")
    db.add(skill)
    await db.flush()
    db.add(PersonaAutomation(persona_id=persona.id, automation_id=blueprint.id))
    await offer_skill(db, persona.id, skill.id)
    personal = await make_personal_skill(db, user.id, persona.id)
    await _group(db, personas=[persona.id], members=[user])

    ran = await _persona_scope.blueprint_run_personas(db, [blueprint.id], user.id)
    assert ran[blueprint.id][0] == persona.id
    assert await _persona_scope.blueprint_run_personas(db, [blueprint.id], other.id) == {}

    offering = await _persona_scope.first_offering_personas(db, user.id, [skill.id, personal.id])
    assert offering[skill.id][0] == persona.id and offering[personal.id][0] == persona.id
    assert await _persona_scope.first_offering_personas(db, other.id, [skill.id]) == {}


@pytest.mark.asyncio
async def test_unreachable_skill_reasons_see_a_group_connection(db):
    user, other = await _user(db), await _user(db)
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    skill = Skill(name=f"s-{uuid.uuid4().hex[:8]}", display_name="S")
    db.add(skill)
    await db.flush()
    await offer_skill(db, persona.id, skill.id)
    await _group(db, personas=[persona.id], members=[user])

    reasons = blueprints_service._unreachable_reasons_for_skills
    assert (await reasons(db, user.id, [skill.id]))[skill.id].kind == "persona_disabled"
    assert (await reasons(db, other.id, [skill.id]))[skill.id].kind == "not_connected"
