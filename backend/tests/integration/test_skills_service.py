"""Integration tests for the Skills SERVICE layer.

Proves the extraction in ``backend/services/skills.py`` is directly
callable and HTTP-agnostic — this is what the Admin Control MCP tools
(``backend/admin_agent/tools/skills.py`` / ``skills_write.py``) call instead
of going through the REST layer. Mirrors
``test_automation_blocks_service.py``'s structure/fixture patterns exactly.

  1. list_skills() returns library skills with the personas offering each;
     optional persona_id filter; personal skills never listed.
  2. get_skill() returns the correct skill for a known id.
  3. get_skill() with an unknown id raises NotFoundError (a plain domain
     exception) — NOT fastapi.HTTPException.
  4. create_skill() persists the row AND writes an audit_admin_actions row
     (SKILL_CONFIRMED, actor = the passed admin).
  5. create_skill() with a dangling mcp_server_id raises
     ValidationError(status_code=400).
  6. create_skill() with a blank explicit name raises ValidationError
     (422 default).
  7. create_skill() with a colliding explicit name raises ConflictError.
  8. update_skill() persists changes AND writes a SKILL_CONFIRMED audit row.
  9. update_skill() with an unknown id raises NotFoundError.
  10. update_skill() with a dangling mcp_server_id raises
      ValidationError(status_code=400).
  11. delete_skill() removes the row and
      writes a CONFIG_FIX_APPLIED audit row.
  12. delete_skill() with an unknown id raises NotFoundError.

The existing HTTP-level tests (test_admin_crud.py) stay green, unmodified,
proving the REST handlers still produce identical responses now that they
are thin wrappers over this service layer.

Audit-row tests use a COMMITTED session (``session_factory``), not the
per-test rolled-back ``db`` fixture — ``write_admin_action`` is
fire-and-forget (``asyncio.create_task``) and opens its own DB session, so
the actor/skill it references via FK must already be committed and visible
to that other session. Mirrors ``test_automation_blocks_service.py``'s
pattern.
"""

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.skill_description import SkillDescriptionDraft
from backend.constants import CONSULT_PERSONA_TOOL_NAME
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaSkill
from backend.db.models.providers import LlmModel, LlmProvider
from backend.schemas.skills import BulkSkillCreate, DeclaredToolIn, SkillCreate, SkillUpdate
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.skills import (
    bulk_create_skills,
    create_skill,
    delete_skill,
    draft_description,
    get_skill,
    list_skills,
    update_skill,
)
from backend.tests.fixtures.persona_access import (
    make_home_persona,
    make_persona,
    set_persona_models,
)
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Per-test transactional DB session (rolled back after each test)
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Session factory for committed reads/writes (audit-row tests)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_committed_admin_user(session_factory: async_sessionmaker) -> User:
    uid = uuid.uuid4()
    async with session_factory() as s:
        await s.flush()
        user = User(
            email=f"committed-admin-{uid}@test.local",
            display_name="Committed Admin",
            sso_subject=f"sub-committed-{uid}",
            role="admin",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _make_committed_model(session_factory: async_sessionmaker) -> LlmModel:
    async with session_factory() as s:
        provider = LlmProvider(
            kind="openai_compatible",
            name=f"provider-{uuid.uuid4()}",
            base_url="https://example.com",
        )
        s.add(provider)
        await s.flush()
        model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
        s.add(model)
        await s.commit()
        await s.refresh(model)
        return model


async def _make_committed_server(session_factory: async_sessionmaker) -> uuid.UUID:
    async with session_factory() as s:
        server = McpServer(
            display_name=f"Server {uuid.uuid4().hex[:8]}",
            base_url="https://example.com/mcp",
            auth_type="none",
        )
        s.add(server)
        await s.commit()
        await s.refresh(server)
        return server.id


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_provider_and_model(db: AsyncSession) -> LlmModel:
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
    db.add(model)
    await db.flush()
    return model


async def _make_persona(db: AsyncSession, **kwargs):
    model = await _make_provider_and_model(db)
    return await make_persona(db, model_id=model.id, **kwargs)


async def _make_owner(db: AsyncSession) -> User:
    user = User(
        email=f"owner-{uuid.uuid4()}@test.local",
        display_name="Owner",
        sso_subject=f"sub-owner-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_personal_skill(
    db: AsyncSession, *, name: str, display_name: str, server_id=None, mcp_tool: str = "tool_a"
) -> Skill:
    """A personal skill: owned by a user, on the persona they reach."""
    owner = await _make_owner(db)
    model = await _make_provider_and_model(db)
    home = await make_home_persona(db, owner.id, model_id=model.id)
    skill = Skill(
        name=name.format(owner=owner.id.hex[:8]),
        display_name=display_name,
        owner_user_id=owner.id,
        owner_persona_id=home.id,
    )
    db.add(skill)
    await db.flush()
    if server_id is not None:
        db.add(SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool=mcp_tool))
    await db.flush()
    return skill


async def _make_mcp_server(db: AsyncSession) -> McpServer:
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    return server


async def _make_skill(
    db: AsyncSession,
    *,
    mcp_server_id: uuid.UUID | None = None,
    display_name: str = "Test Skill",
    mcp_tool: str = "test-tool",
) -> Skill:
    """Create a skill declaring ONE tool (``Skill`` itself
    carries no tool binding; the declared set lives on ``skill_tools``)."""
    if mcp_server_id is None:
        mcp_server_id = (await _make_mcp_server(db)).id
    skill = Skill(
        name=f"skill-{uuid.uuid4()}",
        display_name=display_name,
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=mcp_server_id, mcp_tool=mcp_tool))
    await db.flush()
    return skill


# ---------------------------------------------------------------------------
# list_skills() / get_skill()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_skills_returns_all(db):
    skill_a = await _make_skill(db, display_name="Alpha")
    skill_b = await _make_skill(db, display_name="Beta")

    results = await list_skills()

    ids = {r.id for r in results}
    assert skill_a.id in ids
    assert skill_b.id in ids


@pytest.mark.asyncio
async def test_list_skills_filters_by_persona_and_names_offering_personas(db):
    """The admin Skills list names the SHARED personas offering
    each skill (no group any more); ``persona_id`` narrows to one persona's
    offers."""
    finance = await _make_persona(db, name=f"Finance-{uuid.uuid4().hex[:6]}")
    sales = await _make_persona(db, name=f"Sales-{uuid.uuid4().hex[:6]}")
    offered = await _make_skill(db, display_name="Offered")
    other = await _make_skill(db, display_name="Unattached")
    db.add(PersonaSkill(persona_id=finance.id, skill_id=offered.id))
    db.add(PersonaSkill(persona_id=sales.id, skill_id=offered.id))
    await db.flush()

    results = await list_skills(persona_id=finance.id)
    ids = {r.id for r in results}
    assert offered.id in ids
    assert other.id not in ids

    by_id = {r.id: r for r in await list_skills()}
    # One transaction -> equal created_at; the order is only stable, not
    # meaningful here, so compare sets.
    assert {p.name for p in by_id[offered.id].personas} == {finance.name, sales.name}
    assert by_id[other.id].personas == []
    assert {p.id for p in (await get_skill(offered.id)).personas} == {finance.id, sales.id}


@pytest.mark.asyncio
async def test_personal_skills_never_appear_on_admin_skill_surfaces(db):
    """A skill offered by a private
    persona is hidden from list_skills and 404s on get/update/delete."""
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)
    personal = await _make_personal_skill(
        db, name="p-{owner}-mine", display_name="Mine", server_id=server.id
    )

    assert personal.id not in {r.id for r in await list_skills()}
    with pytest.raises(NotFoundError):
        await get_skill(personal.id)
    with pytest.raises(NotFoundError):
        await update_skill(admin, personal.id, SkillUpdate(display_name="Hijack"))
    with pytest.raises(NotFoundError):
        await delete_skill(admin, personal.id)
    assert await db.get(Skill, personal.id) is not None


@pytest.mark.asyncio
async def test_get_skill_returns_correct_skill(db):
    skill = await _make_skill(db, display_name="Fetch Me")

    result = await get_skill(skill.id)

    assert result.id == skill.id
    assert result.display_name == "Fetch Me"


@pytest.mark.asyncio
async def test_get_skill_unknown_id_raises_not_found_error(db):
    with pytest.raises(NotFoundError):
        await get_skill(uuid.uuid4())


# ---------------------------------------------------------------------------
# create_skill()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_skill_persists_row_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server_id = await _make_committed_server(session_factory)
    body = SkillCreate(
        display_name="Service Created Skill",
        tools=[DeclaredToolIn(mcp_server_id=server_id, mcp_tool="do-thing")],
    )

    before = asyncio.all_tasks()
    result = await create_skill(admin, body)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.display_name == "Service Created Skill"
    assert result.name  # slug auto-derived
    assert [t.mcp_tool for t in result.tools] == ["do-thing"]

    async with session_factory() as s:
        persisted = await s.get(Skill, result.id)
        assert persisted is not None
        assert persisted.display_name == "Service Created Skill"
        tool_rows = (
            (await s.execute(select(SkillTool).where(SkillTool.skill_id == result.id)))
            .scalars()
            .all()
        )
        assert [t.mcp_tool for t in tool_rows] == ["do-thing"]
        assert tool_rows[0].mcp_server_id == server_id

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.SKILL_CONFIRMED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a SKILL_CONFIRMED audit row"
        assert audit_row.confirmed_payload["id"] == str(result.id)
        assert audit_row.confirmed_payload["name"] == result.name
        assert audit_row.tables_written == ["skills", "skill_tools"]


@pytest.mark.asyncio
async def test_create_skill_with_persona_id_attaches_to_that_persona(session_factory):
    """``SkillCreate.persona_id`` attaches the new skill to that
    shared persona in the same transaction (replaces "attach to the group's
    persona")."""
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    async with session_factory() as s:
        persona = Persona(name=f"Attach-{uuid.uuid4().hex[:8]}")
        s.add(persona)
        await s.flush()
        await set_persona_models(s, persona.id, model.id)
        await s.commit()
        await s.refresh(persona)
        persona_id = persona.id

    async with session_factory() as s:
        server = McpServer(
            display_name=f"Server {uuid.uuid4().hex[:8]}",
            base_url="https://example.com/mcp",
            auth_type="none",
        )
        s.add(server)
        await s.commit()
        await s.refresh(server)
        server_id = server.id

    body = SkillCreate(
        display_name="Attached Skill",
        persona_id=persona_id,
        tools=[DeclaredToolIn(mcp_server_id=server_id, mcp_tool="do-thing")],
    )
    before = asyncio.all_tasks()
    result = await create_skill(admin, body)
    await asyncio.gather(*(asyncio.all_tasks() - before))
    assert [p.id for p in result.personas] == [persona_id]

    async with session_factory() as s:
        ps_result = await s.execute(
            select(PersonaSkill).where(
                PersonaSkill.persona_id == persona_id, PersonaSkill.skill_id == result.id
            )
        )
        assert ps_result.scalar_one_or_none() is not None, (
            "create_skill must attach the new skill to the requested persona"
        )

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.SKILL_CONFIRMED.value,
            )
        )
        audit_rows = audit_result.scalars().all()
        create_audit = next(
            r for r in audit_rows if r.confirmed_payload.get("id") == str(result.id)
        )
        assert create_audit.tables_written == ["skills", "skill_tools", "persona_skills"]


@pytest.mark.asyncio
async def test_create_skill_without_persona_id_does_not_attach(session_factory):
    """Without ``persona_id`` a new skill sits in the library, offered by no
    persona: no persona_skills row, and tables_written stays
    exactly ["skills", "skill_tools"]."""
    admin = await _make_committed_admin_user(session_factory)
    server_id = await _make_committed_server(session_factory)

    body = SkillCreate(
        display_name="Library Only Skill",
        tools=[DeclaredToolIn(mcp_server_id=server_id, mcp_tool="do-thing")],
    )
    before = asyncio.all_tasks()
    result = await create_skill(admin, body)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    async with session_factory() as s:
        ps_result = await s.execute(select(PersonaSkill).where(PersonaSkill.skill_id == result.id))
        assert ps_result.scalar_one_or_none() is None

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.SKILL_CONFIRMED.value,
            )
        )
        audit_rows = audit_result.scalars().all()
        create_audit = next(
            r for r in audit_rows if r.confirmed_payload.get("id") == str(result.id)
        )
        assert create_audit.tables_written == ["skills", "skill_tools"]


@pytest.mark.asyncio
async def test_create_skill_with_unknown_persona_id_raises_400(db):
    """A skill can only be attached at creation to an existing persona."""
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)
    for persona_id in (uuid.uuid4(),):
        with pytest.raises(ValidationError) as exc_info:
            await create_skill(
                admin,
                SkillCreate(
                    display_name="Nope",
                    persona_id=persona_id,
                    tools=[DeclaredToolIn(mcp_server_id=server.id, mcp_tool="t")],
                ),
            )
        assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_create_skill_bad_mcp_server_raises_validation_error_400(db):
    admin = await _make_admin_user(db)
    bad_server_id = uuid.uuid4()
    body = SkillCreate(
        display_name="Bad Server Skill",
        tools=[DeclaredToolIn(mcp_server_id=bad_server_id, mcp_tool="do-thing")],
    )

    with pytest.raises(ValidationError) as exc_info:
        await create_skill(admin, body)

    assert exc_info.value.status_code == 400
    assert str(bad_server_id) in str(exc_info.value)


@pytest.mark.asyncio
async def test_create_skill_blank_explicit_name_raises_validation_error_422(db):
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)
    body = SkillCreate(
        name="   ",
        display_name="Blank Name Skill",
        tools=[DeclaredToolIn(mcp_server_id=server.id, mcp_tool="do-thing")],
    )

    with pytest.raises(ValidationError) as exc_info:
        await create_skill(admin, body)

    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_create_skill_duplicate_explicit_name_raises_conflict_error(db):
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)
    existing = await _make_skill(db, mcp_server_id=server.id)

    body = SkillCreate(
        name=existing.name,
        display_name="Duplicate Slug Skill",
        tools=[DeclaredToolIn(mcp_server_id=server.id, mcp_tool="another-tool")],
    )

    with pytest.raises(ConflictError):
        await create_skill(admin, body)


@pytest.mark.asyncio
async def test_create_skill_reserved_consult_persona_name_raises_conflict_error(db):
    """`consult_persona` is a reserved, first-party tool
    name — a skill sharing it would collide with the
    `consult_persona` tool `GroupSubagent._build_consult_tool` registers
    alongside a skill's real tools on any consult-eligible turn.
    Reserved at write time (409), same conflict shape as a duplicate name."""
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)

    body = SkillCreate(
        name=CONSULT_PERSONA_TOOL_NAME,
        display_name="Consult Persona Skill",
        tools=[DeclaredToolIn(mcp_server_id=server.id, mcp_tool="do-thing")],
    )

    with pytest.raises(ConflictError):
        await create_skill(admin, body)


@pytest.mark.asyncio
async def test_create_skill_reserved_read_more_name_raises_conflict_error(db):
    """`read_more` is a reserved, first-party tool name."""
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)

    body = SkillCreate(
        name="read_more",
        display_name="Read More Skill",
        tools=[DeclaredToolIn(mcp_server_id=server.id, mcp_tool="do-thing")],
    )

    with pytest.raises(ConflictError):
        await create_skill(admin, body)


@pytest.mark.asyncio
async def test_create_skill_with_no_tools_creates_a_tool_less_skill(db):
    """A skill uses zero or more tools — an empty declared set
    is a tool-less, pure-instruction skill, created with no skill_tools
    rows (inverted from the schema-level refusal)."""
    admin = await _make_admin_user(db)

    result = await create_skill(
        admin,
        SkillCreate(
            display_name="Tone Coach",
            instructions="Rewrite the user's text in a warmer tone.",
            tools=[],
        ),
    )

    assert result.tools == []
    assert result.instructions == "Rewrite the user's text in a warmer tone."
    rows = (await db.execute(select(SkillTool).where(SkillTool.skill_id == result.id))).all()
    assert rows == []


@pytest.mark.asyncio
async def test_skill_create_duplicate_declared_pair_within_one_skill_rejected():
    """The SAME (mcp_server_id, mcp_tool) pair declared twice in one request
    is rejected at the schema layer — never left to surface as a raw DB
    IntegrityError from the skill_tools UNIQUE constraint."""
    server_id = uuid.uuid4()
    with pytest.raises(PydanticValidationError, match="declared more than once"):
        SkillCreate(
            display_name="Dup Pair Skill",
            tools=[
                DeclaredToolIn(mcp_server_id=server_id, mcp_tool="same-tool"),
                DeclaredToolIn(mcp_server_id=server_id, mcp_tool="same-tool"),
            ],
        )


@pytest.mark.asyncio
async def test_update_skill_with_empty_tools_makes_it_tool_less(db):
    """``tools=[]`` on update replaces the declared set with
    nothing — the skill becomes tool-less; omitting ``tools`` still leaves
    the set untouched."""
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)
    created = await create_skill(
        admin,
        SkillCreate(
            display_name="Soon Tool-less",
            tools=[DeclaredToolIn(mcp_server_id=server.id, mcp_tool="events.list")],
        ),
    )

    untouched = await update_skill(admin, created.id, SkillUpdate(display_name="Renamed"))
    assert [t.mcp_tool for t in untouched.tools] == ["events.list"]

    result = await update_skill(admin, created.id, SkillUpdate(tools=[]))

    assert result.tools == []
    rows = (await db.execute(select(SkillTool).where(SkillTool.skill_id == created.id))).all()
    assert rows == []


@pytest.mark.asyncio
async def test_skill_update_duplicate_declared_pair_within_one_skill_rejected():
    server_id = uuid.uuid4()
    with pytest.raises(PydanticValidationError, match="declared more than once"):
        SkillUpdate(
            tools=[
                DeclaredToolIn(mcp_server_id=server_id, mcp_tool="same-tool"),
                DeclaredToolIn(mcp_server_id=server_id, mcp_tool="same-tool"),
            ]
        )


@pytest.mark.asyncio
async def test_create_skill_writes_one_skill_tools_row_per_declared_tool(db):
    """A multi-tool SkillCreate writes one skill_tools row per declared
    entry, each with ITS OWN mutating override when supplied, and infers
    live (via infer_mutating) when omitted."""
    admin = await _make_admin_user(db)
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
        capability_manifest={
            "tools": [
                {"name": "read-thing", "annotations": {"readOnlyHint": True}},
                {"name": "write-thing", "annotations": {"readOnlyHint": False}},
            ]
        },
        kind="native_mcp",
    )
    db.add(server)
    await db.flush()

    body = SkillCreate(
        display_name="Multi Tool Skill",
        tools=[
            # No override -> inferred live from the read-only annotation.
            DeclaredToolIn(mcp_server_id=server.id, mcp_tool="read-thing"),
            # Explicit override -> wins outright, contradicting the manifest.
            DeclaredToolIn(mcp_server_id=server.id, mcp_tool="write-thing", mutating=False),
        ],
    )

    result = await create_skill(admin, body)

    by_tool = {t.mcp_tool: t for t in result.tools}
    assert by_tool["read-thing"].mutating is False, "inferred live from readOnlyHint=true"
    assert by_tool["write-thing"].mutating is False, (
        "explicit override must win outright, even contradicting the manifest's "
        "readOnlyHint=false (which alone would infer True)"
    )

    tool_rows = (
        (await db.execute(select(SkillTool).where(SkillTool.skill_id == result.id))).scalars().all()
    )
    assert len(tool_rows) == 2


@pytest.mark.asyncio
async def test_create_skill_declares_tools_across_multiple_servers(db):
    """A skill's declared tools may span more than one MCP
    server — the whole point of the redefinition (see migration
    0081's docstring: "the server binds per tool, not per skill")."""
    admin = await _make_admin_user(db)
    server_a = await _make_mcp_server(db)
    server_b = await _make_mcp_server(db)

    body = SkillCreate(
        display_name="Cross-Server Skill",
        tools=[
            DeclaredToolIn(mcp_server_id=server_a.id, mcp_tool="tool-a"),
            DeclaredToolIn(mcp_server_id=server_b.id, mcp_tool="tool-b"),
        ],
    )

    result = await create_skill(admin, body)

    server_ids = {t.mcp_server_id for t in result.tools}
    assert server_ids == {server_a.id, server_b.id}
    tool_names = {t.mcp_tool for t in result.tools}
    assert tool_names == {"tool-a", "tool-b"}


@pytest.mark.asyncio
async def test_create_skill_persists_expects(db):
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)

    body = SkillCreate(
        display_name="Book a meeting",
        expects="attendees and a rough time frame",
        tools=[DeclaredToolIn(mcp_server_id=server.id, mcp_tool="freebusy.query")],
    )

    result = await create_skill(admin, body)

    assert result.expects == "attendees and a rough time frame"

    reloaded = await get_skill(result.id)
    assert reloaded.expects == "attendees and a rough time frame"


@pytest.mark.asyncio
async def test_create_skill_expects_defaults_to_none(db):
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)

    body = SkillCreate(
        display_name="No hint",
        tools=[DeclaredToolIn(mcp_server_id=server.id, mcp_tool="tool")],
    )

    result = await create_skill(admin, body)

    assert result.expects is None


# ---------------------------------------------------------------------------
# update_skill()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_skill_persists_changes_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server_id = await _make_committed_server(session_factory)
    async with session_factory() as db:
        skill = Skill(
            name=f"skill-{uuid.uuid4()}",
            display_name="Original Name",
        )
        db.add(skill)
        await db.flush()
        db.add(SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool="tool"))
        await db.commit()
        await db.refresh(skill)
        skill_id = skill.id

        before = asyncio.all_tasks()
        result = await update_skill(
            admin, skill_id, SkillUpdate(display_name="Renamed via Service")
        )
        await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.display_name == "Renamed via Service"

    async with session_factory() as s:
        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.SKILL_CONFIRMED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a SKILL_CONFIRMED audit row"
        assert audit_row.confirmed_payload["id"] == str(skill_id)
        assert audit_row.confirmed_payload["display_name"] == "Renamed via Service"


@pytest.mark.asyncio
async def test_update_skill_persists_expects(db):
    admin = await _make_admin_user(db)
    skill = await _make_skill(db)

    result = await update_skill(admin, skill.id, SkillUpdate(expects="a date range"))

    assert result.expects == "a date range"

    reloaded = await get_skill(skill.id)
    assert reloaded.expects == "a date range"


@pytest.mark.asyncio
async def test_update_skill_tools_replace_preserves_explicit_override_when_resent(db):
    """The editor always resends the FULL
    declared tool set on save (SkillUpdate.tools REPLACES it — see the
    service module docstring). Proves that resending a PRE-EXISTING
    declared tool's own explicit ``mutating`` override, unchanged, alongside
    an unrelated edit (renaming a DIFFERENT declared tool's skill) makes
    that override survive the replace — the round-trip this change's editor
    depends on."""
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)

    created = await create_skill(
        admin,
        SkillCreate(
            display_name="Has An Override",
            tools=[
                DeclaredToolIn(mcp_server_id=server.id, mcp_tool="events.insert", mutating=True),
            ],
        ),
    )
    assert created.tools[0].mutating is True

    # An "unrelated edit" that ALSO resends the tool set (the editor always
    # does), with the override explicitly repeated unchanged.
    result = await update_skill(
        admin,
        created.id,
        SkillUpdate(
            display_name="Renamed, Still Has An Override",
            tools=[
                DeclaredToolIn(mcp_server_id=server.id, mcp_tool="events.insert", mutating=True),
            ],
        ),
    )

    assert result.display_name == "Renamed, Still Has An Override"
    assert result.tools[0].mutating is True, "explicit override must survive an unrelated edit"

    reloaded = await get_skill(created.id)
    assert reloaded.tools[0].mutating is True


@pytest.mark.asyncio
async def test_update_skill_unknown_id_raises_not_found_error(db):
    admin = await _make_admin_user(db)

    with pytest.raises(NotFoundError):
        await update_skill(admin, uuid.uuid4(), SkillUpdate(display_name="irrelevant"))


@pytest.mark.asyncio
async def test_update_skill_bad_mcp_server_raises_validation_error_400(db):
    admin = await _make_admin_user(db)
    skill = await _make_skill(db)
    bad_server_id = uuid.uuid4()

    with pytest.raises(ValidationError) as exc_info:
        await update_skill(
            admin,
            skill.id,
            SkillUpdate(tools=[DeclaredToolIn(mcp_server_id=bad_server_id, mcp_tool="x")]),
        )

    assert exc_info.value.status_code == 400
    # The rejected update must not have replaced the declared tool set.
    tool_rows = (
        (await db.execute(select(SkillTool).where(SkillTool.skill_id == skill.id))).scalars().all()
    )
    assert len(tool_rows) == 1
    assert tool_rows[0].mcp_server_id != bad_server_id


# ---------------------------------------------------------------------------
# delete_skill()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_skill_removes_row(db):
    admin = await _make_admin_user(db)
    skill = await _make_skill(db)
    await db.flush()

    await delete_skill(admin, skill.id)

    assert await db.get(Skill, skill.id) is None


@pytest.mark.asyncio
async def test_delete_skill_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server_id = await _make_committed_server(session_factory)
    async with session_factory() as db:
        skill = Skill(
            name=f"skill-{uuid.uuid4()}",
            display_name="Delete Me via Service",
        )
        db.add(skill)
        await db.flush()
        db.add(SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool="tool"))
        await db.commit()
        await db.refresh(skill)
        skill_id = skill.id

        before = asyncio.all_tasks()
        await delete_skill(admin, skill_id)
        await asyncio.gather(*(asyncio.all_tasks() - before))

    async with session_factory() as s:
        assert await s.get(Skill, skill_id) is None

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.CONFIG_FIX_APPLIED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a CONFIG_FIX_APPLIED audit row"
        assert audit_row.confirmed_payload["deleted_id"] == str(skill_id)
        assert audit_row.tables_written == ["skills", "skill_tools"]


@pytest.mark.asyncio
async def test_delete_skill_unknown_id_raises_not_found_error(db):
    admin = await _make_admin_user(db)

    with pytest.raises(NotFoundError):
        await delete_skill(admin, uuid.uuid4())


# ---------------------------------------------------------------------------
# bulk_create_skills() (moved out of the router)
# ---------------------------------------------------------------------------


async def _make_committed_manifest_server(
    session_factory: async_sessionmaker, tool_names: list[str]
) -> uuid.UUID:
    """A committed native server whose manifest declares *tool_names*."""
    async with session_factory() as s:
        server = McpServer(
            display_name=f"Server {uuid.uuid4().hex[:8]}",
            base_url="https://example.com/mcp",
            auth_type="none",
            capability_manifest={"tools": [{"name": n} for n in tool_names]},
        )
        s.add(server)
        await s.commit()
        await s.refresh(server)
        return server.id


@pytest.mark.asyncio
async def test_bulk_create_skills_creates_and_skips_with_single_audit_row(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server_id = await _make_committed_manifest_server(session_factory, ["tool_a", "tool_b"])

    body = BulkSkillCreate(
        mcp_server_id=server_id,
        mcp_tools=["tool_a", "tool_b", "not_a_tool"],
    )

    before = asyncio.all_tasks()
    result = await bulk_create_skills(admin, body)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert [s.tools[0].mcp_tool for s in result.created] == ["tool_a", "tool_b"]
    assert [(sk.mcp_tool, sk.reason) for sk in result.skipped] == [("not_a_tool", "unknown_tool")]
    # Bulk-created skills get humanized display names and no persona.
    assert result.created[0].display_name == "Tool A"
    assert all(s.personas == [] for s in result.created)

    async with session_factory() as s:
        rows = await s.execute(
            select(SkillTool.mcp_tool).where(
                SkillTool.skill_id.in_([sk.id for sk in result.created])
            )
        )
        assert set(rows.scalars().all()) == {"tool_a", "tool_b"}

        # ONE summary audit row for the whole batch, not one per skill.
        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.SKILL_CONFIRMED.value,
            )
        )
        audit_rows = audit_result.scalars().all()
        assert len(audit_rows) == 1, "bulk create must write exactly ONE summary audit row"
        payload = audit_rows[0].confirmed_payload
        assert payload["persona_id"] is None
        assert payload["mcp_server_id"] == str(server_id)
        assert payload["created"] == [sk.name for sk in result.created]
        assert payload["skipped"] == [{"mcp_tool": "not_a_tool", "reason": "unknown_tool"}]
        assert audit_rows[0].tables_written == ["skills", "skill_tools"]


@pytest.mark.asyncio
async def test_bulk_create_skills_attaches_each_created_skill_to_the_persona(session_factory):
    """Mirrors create_skill's ``persona_id`` — every skill
    created by the batch is attached to that persona, not just the first."""
    admin = await _make_committed_admin_user(session_factory)
    server_id = await _make_committed_manifest_server(session_factory, ["tool_a", "tool_b"])
    model = await _make_committed_model(session_factory)
    async with session_factory() as s:
        persona = Persona(name=f"Bulk Persona-{uuid.uuid4().hex[:8]}")
        s.add(persona)
        await s.flush()
        await set_persona_models(s, persona.id, model.id)
        await s.commit()
        await s.refresh(persona)
        persona_id = persona.id

    body = BulkSkillCreate(
        persona_id=persona_id, mcp_server_id=server_id, mcp_tools=["tool_a", "tool_b"]
    )
    before = asyncio.all_tasks()
    result = await bulk_create_skills(admin, body)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert len(result.created) == 2
    async with session_factory() as s:
        ps_result = await s.execute(
            select(PersonaSkill.skill_id).where(PersonaSkill.persona_id == persona_id)
        )
        attached_ids = set(ps_result.scalars().all())
        assert attached_ids == {sk.id for sk in result.created}

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.SKILL_CONFIRMED.value,
            )
        )
        audit_rows = audit_result.scalars().all()
        assert len(audit_rows) == 1
        assert audit_rows[0].tables_written == ["skills", "skill_tools", "persona_skills"]


@pytest.mark.asyncio
async def test_bulk_create_skills_skips_already_mapped_tool(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server_id = await _make_committed_manifest_server(session_factory, ["tool_a"])
    async with session_factory() as s:
        existing = Skill(
            name=f"existing-{uuid.uuid4()}",
            display_name="Existing",
        )
        s.add(existing)
        await s.flush()
        s.add(SkillTool(skill_id=existing.id, mcp_server_id=server_id, mcp_tool="tool_a"))
        await s.commit()

    body = BulkSkillCreate(mcp_server_id=server_id, mcp_tools=["tool_a"])

    before = asyncio.all_tasks()
    result = await bulk_create_skills(admin, body)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.created == []
    assert [(sk.mcp_tool, sk.reason) for sk in result.skipped] == [("tool_a", "name_exists")]


@pytest.mark.asyncio
async def test_bulk_create_skills_not_skipped_when_only_declarer_is_personal(db):
    """A tool declared only by an INVISIBLE personal skill (owned by an
    employee) must NOT make bulk-add think it "already exists" — before the fix, the existing-tool
    check counted
    personal skills too, so an admin's bulk-add silently skipped a tool
    nothing they could see actually declares."""
    admin = await _make_admin_user(db)
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
        capability_manifest={"tools": [{"name": "tool_a"}]},
    )
    db.add(server)
    await db.flush()

    await _make_personal_skill(
        db, name="p-{owner}-existing", display_name="Personal Skill", server_id=server.id
    )

    body = BulkSkillCreate(mcp_server_id=server.id, mcp_tools=["tool_a"])
    result = await bulk_create_skills(admin, body)

    assert result.skipped == []
    assert [s.tools[0].mcp_tool for s in result.created] == ["tool_a"]


@pytest.mark.asyncio
async def test_create_skill_explicit_name_matching_personal_skill_slug_basis_succeeds(db):
    """An admin creating a skill with an explicit ``name`` that would have
    collided with a personal skill's UN-prefixed slug now succeeds — the
    owner-derived prefix means a personal
    skill's real ``name`` can never actually match it, so the create-time
    ``ConflictError`` "already exists" check (a 409 oracle, before this
    fix, disclosing a hidden skill's existence to an admin who can't see
    it) never fires."""
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)

    # A personal skill whose display name humanizes/slugifies to
    # "daily-digest" — but whose REAL name is owner-prefixed.
    await _make_personal_skill(db, name="p-{owner}-daily-digest", display_name="Daily Digest")

    created = await create_skill(
        admin,
        SkillCreate(
            name="daily-digest",
            display_name="Daily Digest",
            tools=[DeclaredToolIn(mcp_server_id=server.id, mcp_tool="some_tool")],
        ),
    )
    assert created.name == "daily-digest"


@pytest.mark.asyncio
async def test_bulk_create_skills_dedupes_colliding_slugs_within_batch(db):
    """Characterization: two requested tools whose names humanize to the SAME
    display name ("list_items" and "list-items" → "List Items" → slug
    "list-items") are BOTH created — they are different tools on the server,
    so neither is skipped — with the second one's slug suffix-deduped
    ("list-items-2") so the skills.name UNIQUE constraint holds within the
    single-commit batch.
    """
    admin = await _make_admin_user(db)
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
        capability_manifest={"tools": [{"name": "list_items"}, {"name": "list-items"}]},
    )
    db.add(server)
    await db.flush()

    result = await bulk_create_skills(
        admin,
        BulkSkillCreate(
            mcp_server_id=server.id,
            mcp_tools=["list_items", "list-items"],
        ),
    )

    assert result.skipped == []
    assert [s.tools[0].mcp_tool for s in result.created] == ["list_items", "list-items"]
    # Same humanized display name, distinct suffix-deduped slugs.
    assert [s.display_name for s in result.created] == ["List Items", "List Items"]
    assert [s.name for s in result.created] == ["list-items", "list-items-2"]


@pytest.mark.asyncio
async def test_bulk_create_skills_bad_persona_raises_validation_error_400(db):
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)

    with pytest.raises(ValidationError) as excinfo:
        await bulk_create_skills(
            admin,
            BulkSkillCreate(persona_id=uuid.uuid4(), mcp_server_id=server.id, mcp_tools=["t"]),
        )
    assert excinfo.value.status_code == 400


@pytest.mark.asyncio
async def test_bulk_create_skills_bad_server_raises_validation_error_400(db):
    admin = await _make_admin_user(db)

    with pytest.raises(ValidationError) as excinfo:
        await bulk_create_skills(
            admin,
            BulkSkillCreate(mcp_server_id=uuid.uuid4(), mcp_tools=["t"]),
        )
    assert excinfo.value.status_code == 400


# ---------------------------------------------------------------------------
# draft_description() (moved out of the router)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_draft_description_returns_draft_and_writes_audit_row(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    async with session_factory() as s:
        server = McpServer(
            display_name=f"Draft Server {uuid.uuid4().hex[:8]}",
            base_url="https://example.com/mcp",
            auth_type="none",
            capability_manifest={
                "tools": [
                    {
                        "name": "get_weather",
                        "description": "Get the weather",
                        "inputSchema": {"type": "object", "properties": {"city": {}}},
                    }
                ]
            },
        )
        s.add(server)
        await s.commit()
        await s.refresh(server)

    mock_draft = AsyncMock(return_value=SkillDescriptionDraft(description="A drafted description."))
    before = asyncio.all_tasks()
    # Patch where imported (docs/claude-roles/CLAUDE-CODER.md): services/skills.py does
    # `from backend.admin_agent.skill_description import draft_skill_description`.
    with patch("backend.services.skills.draft_skill_description", new=mock_draft):
        result = await draft_description(admin, server.id, "get_weather")
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.description == "A drafted description."
    # The service resolved the tool's own metadata and passed it through.
    call_kwargs = mock_draft.await_args.kwargs
    assert call_kwargs["tool_name"] == "get_weather"
    assert call_kwargs["tool_description"] == "Get the weather"
    assert call_kwargs["tool_input_schema"] == {"type": "object", "properties": {"city": {}}}
    assert call_kwargs["audit_event_id"] is not None

    async with session_factory() as s:
        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.SKILL_DRAFTED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected a SKILL_DRAFTED audit row"
        assert audit_row.draft_payload["mcp_tool"] == "get_weather"
        assert audit_row.draft_payload["mcp_server_id"] == str(server.id)
        assert "audit_event_id" in audit_row.draft_payload
        assert "token_usage" in audit_row.draft_payload


@pytest.mark.asyncio
async def test_draft_description_unknown_server_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    with pytest.raises(NotFoundError):
        await draft_description(admin, uuid.uuid4(), "any-tool")


@pytest.mark.asyncio
async def test_draft_description_unknown_tool_raises_validation_error_400(db):
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)  # no capability_manifest → no tools

    with pytest.raises(ValidationError) as excinfo:
        await draft_description(admin, server.id, "missing-tool")
    assert excinfo.value.status_code == 400


@pytest.mark.asyncio
async def test_draft_description_model_unset_valueerror_maps_to_validation_error_400(db):
    admin = await _make_admin_user(db)
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
        capability_manifest={"tools": [{"name": "t"}]},
    )
    db.add(server)
    await db.flush()

    with patch(
        "backend.services.skills.draft_skill_description",
        new=AsyncMock(side_effect=ValueError("Studio Assistant model is not configured")),
    ):
        with pytest.raises(ValidationError) as excinfo:
            await draft_description(admin, server.id, "t")
    assert excinfo.value.status_code == 400
    assert "not configured" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Skills v2 fields
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_and_update_skill_persist_instructions(db):
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)

    result = await create_skill(
        admin,
        SkillCreate(
            display_name="Draft replies",
            description="Drafting customer replies.",
            instructions="Reply in the customer's language.",
            tools=[DeclaredToolIn(mcp_server_id=server.id, mcp_tool="mail.draft")],
        ),
    )
    assert result.instructions == "Reply in the customer's language."

    updated = await update_skill(admin, result.id, SkillUpdate(instructions=None))
    assert updated.instructions == ""
    assert updated.description == "Drafting customer replies."

    reloaded = await get_skill(result.id)
    assert (reloaded.instructions, reloaded.description) == ("", "Drafting customer replies.")


def test_skill_schemas_refuse_the_retired_routing_description():
    """``routing_description`` was dropped (migration 0117). The
    create/update schemas refuse a payload carrying it — even ``null`` —
    rather than silently ignoring it like other unknown keys."""
    for payload in ({"routing_description": "x"}, {"routing_description": None}):
        with pytest.raises(PydanticValidationError, match="routing_description"):
            SkillCreate.model_validate({"display_name": "S", "tools": [], **payload})
        with pytest.raises(PydanticValidationError, match="routing_description"):
            SkillUpdate.model_validate(payload)
    # Any other unknown key is still ignored, as before.
    assert SkillUpdate.model_validate({"some_unknown_key": 1}).model_fields_set == set()


@pytest.mark.asyncio
async def test_bulk_create_skills_defaults_description_to_manifest_description(db):
    """One skill per manifest tool — its text
    defaults to that tool's manifest description, and its instructions start
    empty. That text moved from the dropped
    ``routing_description`` to ``description`` (what the ``/`` picker
    shows); a manifest tool with none leaves it NULL."""
    admin = await _make_admin_user(db)
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
        capability_manifest={
            "tools": [
                {"name": "search_orders", "description": "Search orders by customer."},
                {"name": "no_description"},
            ]
        },
    )
    db.add(server)
    await db.flush()

    result = await bulk_create_skills(
        admin,
        BulkSkillCreate(
            mcp_server_id=server.id,
            mcp_tools=["search_orders", "no_description"],
        ),
    )

    by_tool = {s.tools[0].mcp_tool: s for s in result.created}
    assert by_tool["search_orders"].description == "Search orders by customer."
    assert by_tool["no_description"].description is None
    assert all(s.instructions == "" for s in result.created)

    rows = (
        (
            await db.execute(
                select(Skill)
                .where(Skill.id.in_([sk.id for sk in result.created]))
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    assert {r.description for r in rows} == {"Search orders by customer.", None}
