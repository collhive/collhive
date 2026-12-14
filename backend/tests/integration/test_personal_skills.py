"""Integration tests for personal skills
("Teach a skill"; re-homed).

A personal skill belongs to one user (``skills.owner_user_id``) and lives on
exactly one SHARED persona, the persona it was taught on
(``skills.owner_persona_id``); it never has a ``persona_skills`` row.

Covers, in order: the access rule (owner AND currently reaches the home
persona, else dormant) through ``check_skill_access``/
``get_accessible_skills``/the dispatchable checks; the employee-authoring
service (create/update/delete on the home persona, the teach checklist =
the persona's attached tools minus profile-denied, owner-only 404s);
dormancy (disconnect / disable / reconnect) and cascades; admin surfaces
hidden entirely across ``backend.services.skills``/
``personas`` AND their Admin Control tool wrappers; the per-call
dispatch chokepoint's ``capability_revoked`` re-check and
strictest-classification resolution (``backend.agents.groups.base``); and
the stream-wide leak test.

In this file ``shared`` is a shared persona (the home persona), ``_grant``
connects a user to it and every non-personal skill built by ``_make_skill``
is offered by it unless ``offered=False``; ``_make_skill(...,
owner_user_id=u)`` makes a personal skill of ``u`` with ``shared`` as its
home. The non-personal access rules are covered in
``backend/tests/integration/test_rbac.py``.
"""

from __future__ import annotations

import json
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.admin_agent.tools.personas import GetPersonaInput
from backend.admin_agent.tools.personas import get_persona as admin_tool_get_persona
from backend.admin_agent.tools.personas import list_personas as admin_tool_list_personas
from backend.admin_agent.tools.personas_write import (
    AttachSkillToPersonaInput,
    DetachSkillFromPersonaInput,
)
from backend.admin_agent.tools.personas_write import (
    attach_skill_to_persona as admin_tool_attach_skill,
)
from backend.admin_agent.tools.personas_write import (
    detach_skill_from_persona as admin_tool_detach_skill,
)
from backend.admin_agent.tools.skills import GetSkillInput, ListSkillsInput
from backend.admin_agent.tools.skills import get_skill as admin_tool_get_skill
from backend.admin_agent.tools.skills import list_skills as admin_tool_list_skills
from backend.admin_agent.tools.skills_write import DeleteSkillInput, UpdateSkillInput
from backend.admin_agent.tools.skills_write import delete_skill as admin_tool_delete_skill
from backend.admin_agent.tools.skills_write import update_skill as admin_tool_update_skill
from backend.agents.automation_ctx import ceiling_context
from backend.agents.groups.base import (
    AutonomyCeilingError,
    NoSkillsConfiguredError,
    PersonaSubagent,
    UndeclaredToolError,
)
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStepStatus,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AuditToolCallStep
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaServer, PersonaSkill, UserPersona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.rbac.enforce import (
    check_persona_skill_dispatchable,
    check_skill_access,
    check_skill_dispatchable,
    check_skills_dispatchable_batch,
    get_accessible_skills,
)
from backend.schemas.personal_skills import (
    PersonalSkillCreate,
    PersonalSkillToolIn,
    PersonalSkillUpdate,
)
from backend.schemas.skills import SkillUpdate
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError
from backend.services.personal_skills import (
    create_personal_skill,
    delete_personal_skill,
    list_teachable_servers,
    update_personal_skill,
)
from backend.services.personas import (
    attach_skill_to_persona,
    delete_persona,
    detach_skill_from_persona,
    list_attachable_skills,
    list_personas,
)
from backend.services.personas import get_persona as service_get_persona
from backend.services.rbac import list_accessible_skills
from backend.services.skills import delete_skill as admin_delete_skill
from backend.services.skills import get_skill as admin_get_skill
from backend.services.skills import list_skills as admin_list_skills
from backend.services.skills import update_skill as admin_update_skill
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    make_persona,
    offer_skill,
    persona_model_id,
)
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY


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


async def _drain_background_tasks() -> None:
    import asyncio

    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


async def _make_provider(db: AsyncSession) -> LlmProvider:
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"test-provider-{uuid.uuid4()}",
        base_url="https://example.com",
    )
    db.add(provider)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:provider_id, pgp_sym_encrypt(:api_key, :key))"
        ),
        {"provider_id": provider.id, "api_key": "test-api-key", "key": KEY},
    )
    return provider


async def _make_model(db: AsyncSession, provider_id: uuid.UUID) -> LlmModel:
    model = LlmModel(
        provider_id=provider_id, model_identifier="test-model", display_name="Test Model"
    )
    db.add(model)
    await db.flush()
    return model


async def _make_shared(db: AsyncSession, model_id: uuid.UUID, **kwargs) -> Persona:
    """A persona (no backing group)."""
    return await make_persona(db, model_id=model_id, **kwargs)


async def _make_mcp_server(
    db: AsyncSession, *, capability_manifest: dict | None = None
) -> McpServer:
    server = McpServer(
        display_name=f"Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
        capability_manifest=capability_manifest,
    )
    db.add(server)
    await db.flush()
    return server


async def _make_skill(
    db: AsyncSession,
    persona_id: uuid.UUID,
    name: str,
    *,
    owner_user_id: uuid.UUID | None = None,
    offered: bool = True,
) -> Skill:
    """A skill offered by the shared persona *persona_id* unless
     ``offered=False`` (then no persona offers it, so nobody
     reaches it). With *owner_user_id* it is a PERSONAL skill instead
    home persona *persona_id*, no ``persona_skills`` row."""
    skill = Skill(
        name=name,
        display_name=name,
        enabled=True,
        owner_user_id=owner_user_id,
        owner_persona_id=persona_id if owner_user_id is not None else None,
    )
    db.add(skill)
    await db.flush()
    if owner_user_id is None and offered:
        await offer_skill(db, persona_id, skill.id)
    return skill


async def _declare_tool(
    db: AsyncSession,
    skill_id: uuid.UUID,
    server_id: uuid.UUID,
    mcp_tool: str,
    *,
    mutating: bool | None = None,
) -> SkillTool:
    row = SkillTool(
        skill_id=skill_id, mcp_server_id=server_id, mcp_tool=mcp_tool, mutating=mutating
    )
    db.add(row)
    await db.flush()
    return row


async def _make_role_user(db: AsyncSession, *, is_admin: bool = False) -> User:
    await db.flush()
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="admin" if is_admin else "user",
    )
    db.add(user)
    await db.flush()
    return user


async def _grant(db: AsyncSession, user_id: uuid.UUID, persona_id: uuid.UUID) -> None:
    """Equivalent of a legacy group GRANT: *user_id* is
    connected to the shared persona."""
    await connect(db, user_id, persona_id)


def _actor(user: User) -> Actor:
    return Actor.from_user(user)


def _manifest(tool_name: str, *, read_only: bool | None = None) -> dict:
    tool: dict = {
        "name": tool_name,
        "description": f"{tool_name} tool",
        "inputSchema": {"type": "object", "properties": {}},
    }
    if read_only is not None:
        tool["annotations"] = {"readOnlyHint": read_only}
    return {"tools": [tool]}


async def _steps_for(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AuditToolCallStep]:
    result = await db.execute(
        select(AuditToolCallStep)
        .where(AuditToolCallStep.audit_tool_call_id == audit_event_id)
        .order_by(AuditToolCallStep.position)
    )
    return list(result.scalars().all())


def _call_once_then_done(tool_name: str, args: dict | None = None):
    """A `FunctionModel` function that calls *tool_name* exactly once (with
    *args*, default ``{}``), then answers in plain text — whether the call
    succeeded or was denied. Without this, a `FunctionModel` that always
    re-emits the same tool call on every round-trip runs the loop out to
    `DEFAULT_TOOL_CALL_HARD_LIMIT` regardless of what happened to the first
    attempt."""
    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=args or {})])
        return ModelResponse(parts=[TextPart(content="done")])

    return model_fn


async def _disconnect(db: AsyncSession, user_id: uuid.UUID, persona_id: uuid.UUID) -> None:
    await db.execute(
        delete(UserPersona).where(
            UserPersona.user_id == user_id, UserPersona.persona_id == persona_id
        )
    )
    await db.flush()


async def _home(db: AsyncSession):
    """A fresh shared persona (the home persona) plus a user connected to
    it."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    home = await _make_shared(db, model.id)
    user = await _make_role_user(db)
    await _grant(db, user.id, home.id)
    return home, user


async def _taught(
    db: AsyncSession,
    *,
    home: Persona,
    user: User,
    tool_name: str = "do_thing",
    read_only: bool | None = None,
    attach: bool = True,
) -> tuple[Skill, McpServer]:
    """A real personal skill created through the service on *home*, which
    attaches a server publishing *tool_name* (``attach=False`` leaves the
    server unattached; the skill is then built by hand)."""
    server = await _make_mcp_server(
        db, capability_manifest=_manifest(tool_name, read_only=read_only)
    )
    await attach_server(db, home.id, server.id, None)
    out = await create_personal_skill(
        user.id,
        PersonalSkillCreate(
            display_name="Personal",
            persona_id=home.id,
            tools=[PersonalSkillToolIn(mcp_server_id=server.id, mcp_tool=tool_name)],
        ),
    )
    return await db.get(Skill, out.id), server


# ---------------------------------------------------------------------------
# 1 — the access rule: owner AND currently reaches the home
# persona; otherwise dormant
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_owner_reaches_own_personal_skill_through_the_home_persona(db):
    home, owner = await _home(db)
    skill = await _make_skill(db, home.id, f"skill-{uuid.uuid4()}", owner_user_id=owner.id)

    assert await check_skill_access(owner.id, skill.id, db) is True
    assert await check_skill_dispatchable(owner.id, skill.id, db) is True
    assert (await check_skills_dispatchable_batch(owner.id, [skill.id], db))[skill.id] is True
    assert await check_persona_skill_dispatchable(owner.id, home.id, skill.id, db) is True
    assert skill.id in {s.id for s in await get_accessible_skills(owner.id, db)}
    # No persona_skills row, ever.
    assert (
        await db.execute(select(PersonaSkill).where(PersonaSkill.skill_id == skill.id))
    ).first() is None


@pytest.mark.asyncio
async def test_another_user_on_the_same_persona_and_an_admin_never_reach_it(db):
    """A colleague connected to the SAME persona, and an admin (admins are
    users here: the role only opens the portal), are refused by every
    reader — the gate, the dispatchable checks, the listings and the
    picker source."""
    home, owner = await _home(db)
    other = await _make_role_user(db)
    admin = await _make_role_user(db, is_admin=True)
    await _grant(db, other.id, home.id)
    await _grant(db, admin.id, home.id)
    skill = await _make_skill(db, home.id, f"skill-{uuid.uuid4()}", owner_user_id=owner.id)

    for stranger in (other, admin):
        assert await check_skill_access(stranger.id, skill.id, db) is False
        assert await check_skill_dispatchable(stranger.id, skill.id, db) is False
        assert (await check_skills_dispatchable_batch(stranger.id, [skill.id], db))[
            skill.id
        ] is False
        assert await check_persona_skill_dispatchable(stranger.id, home.id, skill.id, db) is False
        assert skill.id not in {s.id for s in await get_accessible_skills(stranger.id, db)}
        assert skill.id not in {s.id for s in await list_accessible_skills(stranger.id)}
    assert skill.id in {s.id for s in await list_accessible_skills(owner.id)}


@pytest.mark.asyncio
async def test_listing_places_it_under_the_home_persona_marked_personal(db):
    home, owner = await _home(db)
    other_persona = await _make_shared(db, await persona_model_id(db, home.id))
    await _grant(db, owner.id, other_persona.id)
    skill = await _make_skill(db, home.id, f"skill-{uuid.uuid4()}", owner_user_id=owner.id)

    listed = next(s for s in await list_accessible_skills(owner.id) if s.id == skill.id)
    assert listed.personal is True
    assert listed.persona_ids == [home.id]


@pytest.mark.asyncio
async def test_dormant_when_disconnected_and_back_unchanged_on_reconnect(db):
    home, owner = await _home(db)
    skill = await _make_skill(db, home.id, f"skill-{uuid.uuid4()}", owner_user_id=owner.id)
    assert await check_skill_access(owner.id, skill.id, db) is True

    await _disconnect(db, owner.id, home.id)

    assert await check_skill_access(owner.id, skill.id, db) is False
    assert await check_skill_dispatchable(owner.id, skill.id, db) is False
    assert skill.id not in {s.id for s in await list_accessible_skills(owner.id)}
    # Kept, not deleted.
    assert await db.get(Skill, skill.id) is not None

    await connect(db, owner.id, home.id)

    assert await check_skill_access(owner.id, skill.id, db) is True
    listed = next(s for s in await list_accessible_skills(owner.id) if s.id == skill.id)
    assert listed.persona_ids == [home.id]


@pytest.mark.asyncio
async def test_dormant_when_the_home_persona_is_disabled_and_back_on_enable(db):
    home, owner = await _home(db)
    skill = await _make_skill(db, home.id, f"skill-{uuid.uuid4()}", owner_user_id=owner.id)

    home.enabled = False
    await db.flush()

    assert await check_skill_access(owner.id, skill.id, db) is False
    assert skill.id not in {s.id for s in await get_accessible_skills(owner.id, db)}

    home.enabled = True
    await db.flush()
    assert await check_skill_access(owner.id, skill.id, db) is True


@pytest.mark.asyncio
async def test_deleting_the_home_persona_cascades_the_skill(db):
    home, owner = await _home(db)
    skill = await _make_skill(db, home.id, f"skill-{uuid.uuid4()}", owner_user_id=owner.id)
    skill_id = skill.id
    admin = await _make_role_user(db, is_admin=True)

    await delete_persona(_actor(admin), home.id)
    db.expire_all()

    assert (await db.execute(select(Skill.id).where(Skill.id == skill_id))).first() is None


@pytest.mark.asyncio
async def test_owner_columns_come_as_a_pair(db):
    """CHECK ``ck_skills_owner_pair``: an owner without a home persona (or
    the reverse) is not storable."""
    from sqlalchemy.exc import IntegrityError

    home, owner = await _home(db)
    db.add(Skill(name=f"half-{uuid.uuid4()}", display_name="half", owner_user_id=owner.id))
    with pytest.raises(IntegrityError):
        await db.flush()
    await db.rollback()


# ---------------------------------------------------------------------------
# 2 — personal skill authoring service (create/update/delete)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_personal_skill_refused_404_unless_the_persona_is_reached(db):
    """Unknown persona, a persona the caller is not connected to, and a
    disabled one all read 404 — and nothing is written."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    unconnected = await _make_shared(db, model.id)
    disabled = await _make_shared(db, model.id, enabled=False)
    user = await _make_role_user(db)
    await _grant(db, user.id, disabled.id)

    for persona_id in (unconnected.id, disabled.id, uuid.uuid4()):
        with pytest.raises(NotFoundError):
            await create_personal_skill(
                user.id,
                PersonalSkillCreate(display_name="My Skill", persona_id=persona_id, tools=[]),
            )
    assert (
        await db.execute(select(Skill.id).where(Skill.owner_user_id == user.id))
    ).first() is None


@pytest.mark.asyncio
async def test_create_stores_the_skill_on_the_taught_persona(db):
    home, user = await _home(db)
    server = await _make_mcp_server(db, capability_manifest=_manifest("real_tool", read_only=True))
    await attach_server(db, home.id, server.id, None)
    private_count = len((await db.execute(select(Persona.id))).all())

    out = await create_personal_skill(
        user.id,
        PersonalSkillCreate(
            display_name="My Digest Skill",
            description="Summarise things",
            expects="a topic",
            persona_id=home.id,
            tools=[PersonalSkillToolIn(mcp_server_id=server.id, mcp_tool="real_tool")],
        ),
    )
    assert out.personal is True
    assert out.display_name == "My Digest Skill"
    assert out.persona_ids == [home.id]
    assert [(t.mcp_tool, t.classification) for t in out.tools] == [("real_tool", "read_only")]

    row = await db.get(Skill, out.id)
    assert row.owner_user_id == user.id
    assert row.owner_persona_id == home.id
    # Naming: an owner-derived slug prefix.
    assert row.name.startswith(f"p-{user.id.hex[:8]}-")
    # No persona_skills row, and no new persona (no "My skills" any more).
    assert (
        await db.execute(select(PersonaSkill).where(PersonaSkill.skill_id == out.id))
    ).first() is None
    assert len((await db.execute(select(Persona.id))).all()) == private_count

    listed = next(s for s in await list_accessible_skills(user.id) if s.id == out.id)
    assert listed.persona_ids == [home.id]
    assert listed.personal is True


@pytest.mark.asyncio
async def test_a_tool_outside_the_personas_attached_set_is_refused_422_naming_only_the_tool(db):
    home, user = await _home(db)
    attached = await _make_mcp_server(db, capability_manifest=_manifest("ok_tool"))
    await attach_server(db, home.id, attached.id, None)
    elsewhere = await _make_mcp_server(db, capability_manifest=_manifest("phantom_tool"))
    # A shared skill declaring it must NOT make it teachable any more
    # (the persona's attached tools only).
    declaring = await _make_skill(db, home.id, f"declaring-{uuid.uuid4()}")
    await _declare_tool(db, declaring.id, elsewhere.id, "phantom_tool")

    with pytest.raises(ValidationError) as exc_info:
        await create_personal_skill(
            user.id,
            PersonalSkillCreate(
                display_name="My Skill",
                persona_id=home.id,
                tools=[PersonalSkillToolIn(mcp_server_id=elsewhere.id, mcp_tool="phantom_tool")],
            ),
        )
    assert exc_info.value.status_code == 422
    assert "phantom_tool" in str(exc_info.value)
    assert declaring.name not in str(exc_info.value)

    # The same server attached by a DIFFERENT persona does not count either.
    other_persona = await _make_shared(db, await persona_model_id(db, home.id))
    await attach_server(db, other_persona.id, elsewhere.id, None)
    await _grant(db, user.id, other_persona.id)
    with pytest.raises(ValidationError):
        await create_personal_skill(
            user.id,
            PersonalSkillCreate(
                display_name="My Skill",
                persona_id=home.id,
                tools=[PersonalSkillToolIn(mcp_server_id=elsewhere.id, mcp_tool="phantom_tool")],
            ),
        )


@pytest.mark.asyncio
async def test_attachment_with_a_tool_list_and_manifest_drift(db):
    """``tool_names`` is a whitelist intersected with the CURRENT manifest."""
    home, user = await _home(db)
    server = await _make_mcp_server(
        db, capability_manifest={"tools": [{"name": "a"}, {"name": "b"}, {"name": "c"}]}
    )
    await attach_server(db, home.id, server.id, ["a", "b", "gone"])

    teachable = await list_teachable_servers(user.id, home.id)
    assert [[t.mcp_tool for t in g.tools] for g in teachable] == [["a", "b"]]

    for tool in ("c", "gone"):
        with pytest.raises(ValidationError):
            await create_personal_skill(
                user.id,
                PersonalSkillCreate(
                    display_name="X",
                    persona_id=home.id,
                    tools=[PersonalSkillToolIn(mcp_server_id=server.id, mcp_tool=tool)],
                ),
            )


@pytest.mark.asyncio
async def test_create_and_update_a_tool_less_personal_skill(db):
    """A personal skill may declare no tools — always allowed,
    even on a persona that attaches nothing."""
    home, user = await _home(db)

    out = await create_personal_skill(
        user.id,
        PersonalSkillCreate(
            display_name="Warm Rewrite",
            description="Rewrite my text in a warmer tone.",
            persona_id=home.id,
            tools=[],
        ),
    )
    assert out.personal is True
    assert out.tools == []

    server = await _make_mcp_server(db, capability_manifest=_manifest("real_tool"))
    await attach_server(db, home.id, server.id, None)
    updated = await update_personal_skill(
        user.id,
        out.id,
        PersonalSkillUpdate(
            display_name="Warmer Rewrite",
            tools=[PersonalSkillToolIn(mcp_server_id=server.id, mcp_tool="real_tool")],
        ),
    )
    assert updated.display_name == "Warmer Rewrite"
    assert [t.mcp_tool for t in updated.tools] == ["real_tool"]
    assert updated.persona_ids == [home.id]

    cleared = await update_personal_skill(user.id, out.id, PersonalSkillUpdate(tools=[]))
    assert cleared.tools == []


@pytest.mark.asyncio
async def test_update_enforces_the_attached_set_and_is_owner_only(db):
    home, user = await _home(db)
    other = await _make_role_user(db)
    await _grant(db, other.id, home.id)
    personal, _server = await _taught(db, home=home, user=user)
    outside = await _make_mcp_server(db, capability_manifest=_manifest("nope"))

    with pytest.raises(ValidationError) as exc_info:
        await update_personal_skill(
            user.id,
            personal.id,
            PersonalSkillUpdate(
                tools=[PersonalSkillToolIn(mcp_server_id=outside.id, mcp_tool="nope")]
            ),
        )
    assert exc_info.value.status_code == 422

    admin = await _make_role_user(db, is_admin=True)
    shared_skill = await _make_skill(db, home.id, f"lib-{uuid.uuid4()}")
    for stranger in (other, admin):
        with pytest.raises(NotFoundError):
            await update_personal_skill(
                stranger.id, personal.id, PersonalSkillUpdate(display_name="hijack")
            )
        with pytest.raises(NotFoundError):
            await delete_personal_skill(stranger.id, personal.id)
    # A shared library skill reads the same for the owner: not theirs.
    with pytest.raises(NotFoundError):
        await update_personal_skill(user.id, shared_skill.id, PersonalSkillUpdate(display_name="x"))
    assert await db.get(Skill, personal.id) is not None

    await delete_personal_skill(user.id, personal.id)
    assert (await db.execute(select(Skill.id).where(Skill.id == personal.id))).first() is None
    with pytest.raises(NotFoundError):
        await delete_personal_skill(user.id, personal.id)


@pytest.mark.asyncio
async def test_teach_checklist_is_the_attached_tools_minus_profile_denied(db):
    """The checklist = the home persona's attached tools
    (NULL = the manifest) minus what the caller's security profile denies;
    a tool outside it is refused (422) — the profile-denied sibling too."""
    from backend.tests.fixtures.security_profiles import assign_profile

    home, user = await _home(db)
    server = await _make_mcp_server(
        db, capability_manifest={"tools": [{"name": "read_it"}, {"name": "wipe_it"}]}
    )
    await attach_server(db, home.id, server.id, None)
    # A skill of the shared library declaring other tools must not widen it.
    other_server = await _make_mcp_server(db, capability_manifest=_manifest("lib_tool"))
    lib = await _make_skill(db, home.id, f"lib-{uuid.uuid4()}")
    await _declare_tool(db, lib.id, other_server.id, "lib_tool")
    await assign_profile(db, user.id, tools={(server.id, "wipe_it"): "deny"})

    groups = await list_teachable_servers(user.id, home.id)
    assert len(groups) == 1
    assert groups[0].mcp_server_id == server.id
    assert [t.mcp_tool for t in groups[0].tools] == ["read_it"]

    with pytest.raises(ValidationError) as exc_info:
        await create_personal_skill(
            user.id,
            PersonalSkillCreate(
                display_name="My wiper",
                persona_id=home.id,
                tools=[PersonalSkillToolIn(mcp_server_id=server.id, mcp_tool="wipe_it")],
            ),
        )
    assert exc_info.value.status_code == 422
    assert "wipe_it" in str(exc_info.value)
    created = await create_personal_skill(
        user.id,
        PersonalSkillCreate(
            display_name="My reader",
            persona_id=home.id,
            tools=[PersonalSkillToolIn(mcp_server_id=server.id, mcp_tool="read_it")],
        ),
    )
    assert [t.mcp_tool for t in created.tools] == ["read_it"]


@pytest.mark.asyncio
async def test_teachable_tools_404_unless_the_persona_is_reached(db):
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    persona = await _make_shared(db, model.id)
    user = await _make_role_user(db)
    server = await _make_mcp_server(db, capability_manifest=_manifest("t"))
    await attach_server(db, persona.id, server.id, None)

    for persona_id in (uuid.uuid4(), persona.id):  # unknown; not connected
        with pytest.raises(NotFoundError):
            await list_teachable_servers(user.id, persona_id)


# ---------------------------------------------------------------------------
# 3 — hidden from admins entirely
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_services_hide_personal_skills(db):
    home, user = await _home(db)
    personal, _server = await _taught(db, home=home, user=user)

    admin_user = await _make_role_user(db, is_admin=True)
    actor = _actor(admin_user)

    listed = await admin_list_skills()
    assert personal.id not in {s.id for s in listed}

    with pytest.raises(NotFoundError):
        await admin_get_skill(personal.id)
    with pytest.raises(NotFoundError):
        await admin_update_skill(actor, personal.id, SkillUpdate(display_name="hijacked"))
    with pytest.raises(NotFoundError):
        await admin_delete_skill(actor, personal.id)


@pytest.mark.asyncio
async def test_persona_surfaces_hide_personal_skills(db):
    home, user = await _home(db)
    personal, _server = await _taught(db, home=home, user=user)

    detail = await service_get_persona(home.id)
    assert personal.id not in {s.id for s in detail.skills}
    row = next(p for p in await list_personas() if p.id == home.id)
    assert row.skill_count == 0  # no count either

    attachable = await list_attachable_skills(home.id)
    assert personal.id not in {s.id for s in attachable}

    admin_user = await _make_role_user(db, is_admin=True)
    actor = _actor(admin_user)
    with pytest.raises(ValidationError):
        await attach_skill_to_persona(actor, home.id, personal.id)
    with pytest.raises(NotFoundError):
        await detach_skill_from_persona(actor, home.id, personal.id)


@pytest.mark.asyncio
async def test_tools_hide_personal_skills(db):
    """Every admin-assistant tool that could see a skill inherits the
    same hidden-from-admins behaviour through the shared service layer."""
    home, user = await _home(db)
    personal, _server = await _taught(db, home=home, user=user)

    admin_user = await _make_role_user(db, is_admin=True)
    actor = _actor(admin_user)

    listed = await admin_tool_list_skills(ListSkillsInput(), actor=actor)
    assert personal.id not in {s.id for s in listed}
    with pytest.raises(NotFoundError):
        await admin_tool_get_skill(GetSkillInput(skill_id=personal.id), actor=actor)
    with pytest.raises(NotFoundError):
        await admin_tool_update_skill(
            UpdateSkillInput(skill_id=personal.id, display_name="hijacked"), actor=actor
        )
    with pytest.raises(NotFoundError):
        await admin_tool_delete_skill(DeleteSkillInput(skill_id=personal.id), actor=actor)

    persona_detail = await admin_tool_get_persona(GetPersonaInput(persona_id=home.id), actor=actor)
    assert personal.id not in {s.id for s in persona_detail.skills}
    personas = await admin_tool_list_personas(new_list_personas_input(), actor=actor)
    assert next(p for p in personas if p.id == home.id).skill_count == 0

    with pytest.raises(ValidationError):
        await admin_tool_attach_skill(
            AttachSkillToPersonaInput(persona_id=home.id, skill_id=personal.id), actor=actor
        )
    with pytest.raises(NotFoundError):
        await admin_tool_detach_skill(
            DetachSkillFromPersonaInput(persona_id=home.id, skill_id=personal.id), actor=actor
        )


def new_list_personas_input():
    from backend.admin_agent.tools.personas import ListPersonasInput

    return ListPersonasInput()


# ---------------------------------------------------------------------------
# 4 — per-call dispatch: capability_revoked + strictest classification
# ---------------------------------------------------------------------------


def _resolve_to(model_fn):
    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    return _resolve_model


async def _run_personal(db, *, home, user, personal, tool_name, dispatched=None, ceiling=None):
    async def _mcp_result(base_url, server_name, tool_name_, arguments, **kwargs):
        if dispatched is not None:
            dispatched.append(tool_name_)
        return "ok"

    audit_event_id = uuid.uuid4()
    with (
        patch(
            "backend.agents.groups.base.resolve_model",
            side_effect=_resolve_to(_call_once_then_done(tool_name)),
        ),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        if ceiling is None:
            result = await PersonaSubagent(home.id, personal.id).run(
                user_id=user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="do the thing",
                db=db,
            )
        else:
            async with ceiling_context(ceiling):
                result = await PersonaSubagent(home.id, personal.id).run(
                    user_id=user.id,
                    audit_event_id=audit_event_id,
                    sequence=0,
                    message="do the thing",
                    db=db,
                )
    return result, audit_event_id


@pytest.mark.asyncio
async def test_dispatch_succeeds_while_the_home_persona_attaches_the_tool(db):
    home, user = await _home(db)
    personal, _server = await _taught(db, home=home, user=user, tool_name="do_thing")
    dispatched: list[str] = []

    result, _ = await _run_personal(
        db, home=home, user=user, personal=personal, tool_name=personal.name, dispatched=dispatched
    )

    assert dispatched == ["do_thing"]
    assert result.calls[0].skill_name == personal.name


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["detached", "narrowed", "left_manifest"])
async def test_dispatch_capability_revoked_when_the_persona_stops_attaching_the_tool(db, how):
    """Create-time passes; the home persona then detaches the server /
    narrows ``tool_names`` / the tool leaves the manifest — the next call is
    denied as ``capability_revoked`` (UndeclaredToolError), never allowed
    through a stale create-time check."""
    home, user = await _home(db)
    personal, server = await _taught(db, home=home, user=user, tool_name="do_thing")
    if how == "detached":
        await db.execute(delete(PersonaServer).where(PersonaServer.persona_id == home.id))
    elif how == "narrowed":
        await attach_server(db, home.id, server.id, ["something_else"])
    else:
        server.capability_manifest = _manifest("renamed_tool")
    await db.flush()

    dispatched: list[str] = []
    with pytest.raises(UndeclaredToolError):
        _result, _ = await _run_personal(
            db,
            home=home,
            user=user,
            personal=personal,
            tool_name=personal.name,
            dispatched=dispatched,
        )
    assert dispatched == [], "capability_revoked must deny before real dispatch"


@pytest.mark.asyncio
async def test_dispatch_denied_as_capability_revoked_audits_the_step(db):
    home, user = await _home(db)
    personal, _server = await _taught(db, home=home, user=user, tool_name="do_thing")
    await db.execute(delete(PersonaServer).where(PersonaServer.persona_id == home.id))
    await db.flush()
    audit_event_id = uuid.uuid4()
    with (
        patch(
            "backend.agents.groups.base.resolve_model",
            side_effect=_resolve_to(_call_once_then_done(personal.name)),
        ),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=AssertionError),
        pytest.raises(UndeclaredToolError),
    ):
        await PersonaSubagent(home.id, personal.id).run(
            user_id=user.id, audit_event_id=audit_event_id, sequence=0, message="go", db=db
        )
    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert len(steps) == 1
    assert steps[0].status == AuditStepStatus.UNDECLARED_TOOL_DENIED.value


@pytest.mark.asyncio
async def test_a_run_for_a_dormant_or_foreign_personal_skill_is_not_built(db):
    """Registration-time backstop (``PersonaSubagent._load``): another
    user, a disconnected owner (persona unusable), and a run under a
    persona that is not the home persona all raise."""
    home, owner = await _home(db)
    other = await _make_role_user(db)
    await _grant(db, other.id, home.id)
    elsewhere = await _make_shared(db, await persona_model_id(db, home.id))
    await _grant(db, owner.id, elsewhere.id)
    personal, _server = await _taught(db, home=home, user=owner)

    async def _try(persona_id, user_id):
        with (
            patch(
                "backend.agents.groups.base.resolve_model",
                side_effect=_resolve_to(lambda m, i: None),
            ),
            pytest.raises((NoSkillsConfiguredError, Exception)) as exc_info,
        ):
            await PersonaSubagent(persona_id, personal.id).run(
                user_id=user_id, audit_event_id=uuid.uuid4(), sequence=0, message="x", db=db
            )
        return exc_info.type

    assert await _try(home.id, other.id) is NoSkillsConfiguredError
    assert await _try(elsewhere.id, owner.id) is NoSkillsConfiguredError


@pytest.mark.asyncio
async def test_strictest_classification_blocks_under_ceiling_when_shared_declaration_overridden(
    db,
):
    """A reachable shared skill declares the same pair with an explicit
    ``mutating=True`` OVERRIDE though the manifest says read-only; the
    personal skill's own row has no override. The per-declaration bypass stays
    closed for personal skills: the strictest
    declaration wins, so the read-only ceiling denies the call."""
    home, user = await _home(db)
    server = await _make_mcp_server(db, capability_manifest=_manifest("do_thing", read_only=True))
    await attach_server(db, home.id, server.id, None)
    granting = await _make_skill(db, home.id, f"granting-{uuid.uuid4()}")
    await _declare_tool(db, granting.id, server.id, "do_thing", mutating=True)
    out = await create_personal_skill(
        user.id,
        PersonalSkillCreate(
            display_name="Personal",
            persona_id=home.id,
            tools=[PersonalSkillToolIn(mcp_server_id=server.id, mcp_tool="do_thing")],
        ),
    )
    personal = await db.get(Skill, out.id)

    with (
        patch(
            "backend.agents.groups.base.resolve_model",
            side_effect=_resolve_to(_call_once_then_done(personal.name)),
        ),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=AssertionError),
        pytest.raises(AutonomyCeilingError),
    ):
        async with ceiling_context("read_only"):
            await PersonaSubagent(home.id, personal.id).run(
                user_id=user.id, audit_event_id=uuid.uuid4(), sequence=0, message="go", db=db
            )


@pytest.mark.asyncio
async def test_read_only_tool_runs_under_the_read_only_ceiling(db):
    home, user = await _home(db)
    personal, _server = await _taught(db, home=home, user=user, read_only=True)
    result, _ = await _run_personal(
        db, home=home, user=user, personal=personal, tool_name=personal.name, ceiling="read_only"
    )
    assert len(result.calls) == 1


# ---------------------------------------------------------------------------
# 5 — the stream-wide leak test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_personal_skill_never_leaks_to_another_user_sharing_the_persona(db):
    """A second user connected to the SAME persona runs a real turn: the
    personal skill's name/description must appear in NO registered
    pydantic-ai tool and NO trace event payload, and it is absent from that
    user's listing. The owner's own run registers it and can dispatch it."""
    home, owner = await _home(db)
    other = await _make_role_user(db)
    await _grant(db, other.id, home.id)

    secret_description = "MY VERY PRIVATE PROSE ABOUT MY OWN WORKFLOW"
    server = await _make_mcp_server(db, capability_manifest=_manifest("personal_tool"))
    await attach_server(db, home.id, server.id, None)
    created = await create_personal_skill(
        owner.id,
        PersonalSkillCreate(
            display_name="Owner's Secret Skill",
            description=secret_description,
            persona_id=home.id,
            tools=[PersonalSkillToolIn(mcp_server_id=server.id, mcp_tool="personal_tool")],
        ),
    )
    personal = await db.get(Skill, created.id)

    captured_tools: list = []

    def _capture_agent(model_arg, *, tools=(), **kwargs):
        captured_tools.extend(tools)
        from pydantic_ai import Agent

        return Agent(model_arg, tools=tools, **kwargs)

    events: list[tuple[str, dict | None]] = []

    def _capture_trace_event(audit_event_id_, sequence, event_type, actor, payload=None):
        events.append((str(event_type), payload))

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        return "ok"

    # The other user's plain run under the persona: it attaches the same
    # tool, so it works for them as a persona-attached tool — never under
    # the owner's skill name.
    with (
        patch(
            "backend.agents.groups.base.resolve_model",
            side_effect=_resolve_to(_call_once_then_done("personal_tool")),
        ),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
        patch("backend.agents.groups.base.Agent", side_effect=_capture_agent),
        patch("backend.agents.groups.base.write_trace_event", side_effect=_capture_trace_event),
    ):
        await PersonaSubagent(home.id, None).run(
            user_id=other.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message="use the tool",
            db=db,
        )

    assert personal.name not in {t.name for t in captured_tools}
    for t in captured_tools:
        assert secret_description not in (t.description or "")
    for event_type, payload in events:
        blob = json.dumps(payload, default=str)
        assert personal.name not in blob, f"{event_type!r} leaked the personal skill's name"
        assert secret_description not in blob

    assert personal.id not in {s.id for s in await list_accessible_skills(other.id)}
    # Even a run built FOR the personal skill refuses a non-owner.
    with (
        patch(
            "backend.agents.groups.base.resolve_model", side_effect=_resolve_to(lambda m, i: None)
        ),
        pytest.raises(NoSkillsConfiguredError),
    ):
        await PersonaSubagent(home.id, personal.id).run(
            user_id=other.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message="use the owner's skill",
            db=db,
        )

    # The OWNER's run registers it and can dispatch it.
    owner_tools: list = []

    def _capture_owner(model_arg, *, tools=(), **kwargs):
        owner_tools.extend(tools)
        from pydantic_ai import Agent

        return Agent(model_arg, tools=tools, **kwargs)

    with (
        patch(
            "backend.agents.groups.base.resolve_model",
            side_effect=_resolve_to(_call_once_then_done(personal.name)),
        ),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
        patch("backend.agents.groups.base.Agent", side_effect=_capture_owner),
    ):
        owner_result = await PersonaSubagent(home.id, personal.id).run(
            user_id=owner.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message="use my secret skill",
            db=db,
        )
    assert personal.name in {t.name for t in owner_tools}
    assert owner_result.calls[0].skill_name == personal.name
    owner_row = next(s for s in await list_accessible_skills(owner.id) if s.id == personal.id)
    assert owner_row.personal is True
    assert owner_row.tools[0].mcp_tool == "personal_tool"
