"""Integration tests for the Personas domain's Admin Control tools.

Mirrors ``test_skills_admin_tools.py`` — read tools (``list_personas`` /
``get_persona``) plus the five mutating, confirm-gated tools
(``create_persona`` / ``update_persona`` / ``delete_persona`` /
``attach_skill_to_persona`` / ``detach_skill_from_persona``). No LLM/agent
loop involved — calls ``run_admin_tool`` directly.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import Ref, UiEffect, get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.automations import Automation
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaAutomation, PersonaSkill
from backend.db.models.providers import LlmModel, LlmProvider
from backend.tests.fixtures.persona_access import set_persona_models
from backend.tests.integration.conftest import _current_test_session

pytestmark = pytest.mark.default_own_automation_persona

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


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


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


async def _make_persona(
    db: AsyncSession, *, model: LlmModel, name: str = "Test Persona"
) -> Persona:
    persona = Persona(name=name)
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, model.id)
    return persona


async def _make_committed_persona(
    session_factory: async_sessionmaker, model_id: uuid.UUID, *, name: str | None = None
) -> Persona:
    # Uniquely suffixed by default: every committed persona
    # here is never deleted, and migration 0099's case-insensitive
    # uniqueness index on `personas.name` means a repeated literal
    # ("Committed Persona") would collide with itself across the several
    # call sites in this file (including two calls in the SAME test —
    # see test_list_attachable_skills_tool_shows_other_personas) and
    # across repeated suite runs.
    name = name or f"Committed Persona-{uuid.uuid4().hex[:8]}"
    async with session_factory() as s:
        persona = Persona(name=name)
        s.add(persona)
        await s.flush()
        await set_persona_models(s, persona.id, model_id)
        await s.commit()
        await s.refresh(persona)
        return persona


async def _make_skill(db: AsyncSession, *, model: LlmModel) -> Skill:
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    skill = Skill(name=f"skill-{uuid.uuid4()}", display_name="A Skill")
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t", mutating=False))
    await db.flush()
    return skill


async def _make_committed_skill(session_factory: async_sessionmaker, model_id: uuid.UUID) -> Skill:
    async with session_factory() as s:
        server = McpServer(
            display_name=f"Server {uuid.uuid4().hex[:8]}",
            base_url="https://example.com/mcp",
            auth_type="none",
        )
        s.add(server)
        await s.flush()
        skill = Skill(name=f"skill-{uuid.uuid4()}", display_name="A Skill")
        s.add(skill)
        await s.flush()
        s.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t", mutating=False))
        await s.commit()
        await s.refresh(skill)
        return skill


def _make_confirm_cb(decision: bool, calls: list):
    async def _cb(tool, args):
        calls.append((tool.name, args))
        return decision

    return _cb


async def _run_and_drain(*args, **kwargs):
    before = asyncio.all_tasks()
    result = await run_admin_tool(*args, **kwargs)
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending)
    return result


async def _drain_background_tasks() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


# ---------------------------------------------------------------------------
# 1. Read tools: list_personas / get_persona
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_personas_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona_a = await _make_persona(db, model=model, name="Alpha")
    persona_b = await _make_persona(db, model=model, name="Beta")

    tool = get_admin_tool("list_personas")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)
    result = await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    ids = {p.id for p in result.payload}
    assert persona_a.id in ids
    assert persona_b.id in ids


@pytest.mark.asyncio
async def test_get_persona_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model, name="Fetch Me")

    tool = get_admin_tool("get_persona")
    assert tool is not None
    assert tool.mutating is False

    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    result = await _run_and_drain(tool, {"persona_id": str(persona.id)}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    assert result.payload.id == persona.id
    assert result.payload.name == "Fetch Me"


@pytest.mark.asyncio
async def test_get_persona_unknown_id_returns_clean_error_result(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("get_persona")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"persona_id": str(uuid.uuid4())},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )

    assert result.status == "error"
    assert "not found" in result.error.lower()


def test_read_persona_tools_do_not_declare_on_success_ui():
    for name in ("list_personas", "get_persona", "list_attachable_skills"):
        tool = get_admin_tool(name)
        assert tool is not None
        assert tool.on_success_ui is None


# ---------------------------------------------------------------------------
# 1b. Read tool: list_attachable_skills
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_attachable_skills_tool_shows_attached_and_unattached(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    persona = await _make_committed_persona(session_factory, model.id)
    attached_skill = await _make_committed_skill(session_factory, model.id)
    unattached_skill = await _make_committed_skill(session_factory, model.id)
    async with session_factory() as s:
        s.add(PersonaSkill(persona_id=persona.id, skill_id=attached_skill.id))
        await s.commit()

    tool = get_admin_tool("list_attachable_skills")
    assert tool is not None
    assert tool.mutating is False

    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    result = await run_admin_tool(tool, {"persona_id": str(persona.id)}, actor=admin, audit_ctx=ctx)
    await _drain_background_tasks()

    assert result.status == "success"
    by_id = {row.id: row for row in result.payload}
    assert by_id[attached_skill.id].attached is True
    assert by_id[unattached_skill.id].attached is False


@pytest.mark.asyncio
async def test_list_attachable_skills_tool_shows_other_personas(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    persona_a = await _make_committed_persona(session_factory, model.id)
    persona_b = await _make_committed_persona(session_factory, model.id)
    skill = await _make_committed_skill(session_factory, model.id)
    async with session_factory() as s:
        s.add(PersonaSkill(persona_id=persona_b.id, skill_id=skill.id))
        await s.commit()

    tool = get_admin_tool("list_attachable_skills")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"persona_id": str(persona_a.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    await _drain_background_tasks()

    assert result.status == "success"
    row = next(r for r in result.payload if r.id == skill.id)
    # Attached to persona_b, not persona_a — visible from persona_a's
    # listing as an "also in" marker, and not marked attached for persona_a.
    assert row.attached is False
    assert row.other_personas == [persona_b.name]


@pytest.mark.asyncio
async def test_list_attachable_skills_tool_excludes_personal_skill(session_factory):
    """A personal skill (owned, on a home
    persona) must never appear as an attach candidate, mirroring the REST route
    exactly (backend.services.personas.list_attachable_skills)."""
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    persona = await _make_committed_persona(session_factory, model.id)
    async with session_factory() as s:
        await s.flush()
        owner = User(
            email=f"owner-{uuid.uuid4()}@test.local",
            display_name="Owner",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        s.add(owner)
        await s.flush()
        # Personal = owned, on a home persona (the one listed).
        personal_skill = Skill(
            name=f"personal-{uuid.uuid4()}",
            display_name="Personal Skill",
            owner_user_id=owner.id,
            owner_persona_id=persona.id,
        )
        s.add(personal_skill)
        await s.commit()
        personal_skill_id = personal_skill.id

    tool = get_admin_tool("list_attachable_skills")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"persona_id": str(persona.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert personal_skill_id not in {row.id for row in result.payload}


@pytest.mark.asyncio
async def test_list_attachable_skills_unknown_persona_returns_clean_error_result(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("list_attachable_skills")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"persona_id": str(uuid.uuid4())},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    assert result.status == "error"


# ---------------------------------------------------------------------------
# 2. Registration
# ---------------------------------------------------------------------------


def test_mutating_persona_tools_are_registered_mutating():
    for name in (
        "create_persona",
        "update_persona",
        "delete_persona",
        "attach_skill_to_persona",
        "detach_skill_from_persona",
    ):
        tool = get_admin_tool(name)
        assert tool is not None, f"{name} must be registered"
        assert tool.mutating is True, f"{name} must be mutating=True"


def test_create_persona_tool_declares_on_success_ui_navigate_to_personas_page():
    tool = get_admin_tool("create_persona")
    assert tool is not None
    assert tool.on_success_ui == UiEffect(navigate="/admin/personas", focus=Ref("result.id"))


# ---------------------------------------------------------------------------
# 3. create_persona: confirmed executes via service + dual audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_persona_tool_confirmed_executes_via_service_and_dual_audits(
    session_factory,
):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    tool = get_admin_tool("create_persona")
    assert tool is not None

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await run_admin_tool(
        tool,
        {"name": "Confirmed New Persona", "models": [{"model_id": str(model.id)}]},
        actor=admin,
        audit_ctx=ctx,
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.name == "Confirmed New Persona"
    new_persona_id = result.payload.id

    async with session_factory() as s:
        persisted = await s.get(Persona, new_persona_id)
        assert persisted is not None
        # A new persona has no chat hard limit, 50 per automation step.
        assert (persisted.tool_call_hard_limit, persisted.automation_tool_call_hard_limit) == (
            None,
            50,
        )
        assert result.payload.tool_call_hard_limit is None
        assert result.payload.tool_failure_retry_limit == 10

        action_rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.PERSONA_CREATED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(action_rows) == 1
        assert action_rows[0].confirmed_payload["id"] == str(new_persona_id)
        assert action_rows[0].confirmed_payload["tool_call_hard_limit"] is None
        assert action_rows[0].confirmed_payload["automation_tool_call_hard_limit"] == 50


@pytest.mark.asyncio
async def test_create_persona_tool_declined_via_confirm_cb_creates_nothing(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    tool = get_admin_tool("create_persona")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    before_count = (await db.execute(select(func.count()).select_from(Persona))).scalar_one()

    result = await _run_and_drain(
        tool,
        {"name": "Should Never Exist", "models": [{"model_id": str(model.id)}]},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"

    after_count = (await db.execute(select(func.count()).select_from(Persona))).scalar_one()
    assert after_count == before_count


@pytest.mark.asyncio
async def test_create_persona_tool_duplicate_name_returns_error_result(db):
    """The tool surfaces the SAME 409-shaped ``ConflictError``
    the REST API returns — ``run_admin_tool``'s generic ``ServiceError`` ->
    ``error`` ``AdminToolResult`` mapping (``backend/admin_agent/tools/
    wrapper.py``), never a raised exception."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    await _make_persona(db, model=model, name="Finance")
    tool = get_admin_tool("create_persona")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"name": "FINANCE", "models": [{"model_id": str(model.id)}]},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "error"
    assert "Finance" in result.error


@pytest.mark.asyncio
async def test_update_persona_tool_rename_to_existing_name_returns_error_result(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    await _make_persona(db, model=model, name="Finance")
    other = await _make_persona(db, model=model, name="Support")
    tool = get_admin_tool("update_persona")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"persona_id": str(other.id), "name": "finance"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "error"
    assert "Finance" in result.error


# ---------------------------------------------------------------------------
# 4. update_persona / delete_persona
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_persona_tool_confirmed_partial_patch(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    persona = await _make_committed_persona(session_factory, model.id)

    tool = get_admin_tool("update_persona")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"persona_id": str(persona.id), "description": "Now with a description"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.description == "Now with a description"
    assert result.payload.name == persona.name  # untouched field preserved


@pytest.mark.asyncio
async def test_update_persona_tool_sets_the_tool_call_limits_audited(session_factory):
    """The Admin Assistant reads and sets both limits — behind
    the confirm gate (an approved call), audited like any persona field."""
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    persona = await _make_committed_persona(session_factory, model.id)
    calls: list = []

    result = await run_admin_tool(
        get_admin_tool("update_persona"),
        {
            "persona_id": str(persona.id),
            "tool_call_hard_limit": 12,
            "tool_call_soft_limit": 4,
            "automation_tool_call_hard_limit": 7,
            "tool_failure_retry_limit": 4,
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=_make_confirm_cb(True, calls),
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert calls and calls[0][0] == "update_persona", "a mutating tool is confirm-gated"
    assert (result.payload.tool_call_hard_limit, result.payload.tool_call_soft_limit) == (12, 4)
    async with session_factory() as s:
        row = await s.get(Persona, persona.id)
        assert (row.tool_call_hard_limit, row.tool_call_soft_limit) == (12, 4)
        assert row.automation_tool_call_hard_limit == 7
        assert row.tool_failure_retry_limit == 4
        [action] = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.PERSONA_UPDATED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
    assert action.confirmed_payload["tool_call_hard_limit"] == 12
    assert action.confirmed_payload["tool_call_soft_limit"] == 4
    assert action.confirmed_payload["automation_tool_call_hard_limit"] == 7
    assert action.confirmed_payload["tool_failure_retry_limit"] == 4

    # The read tool shows them.
    read = await run_admin_tool(
        get_admin_tool("get_persona"),
        {"persona_id": str(persona.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    assert (read.payload.tool_call_hard_limit, read.payload.tool_call_soft_limit) == (12, 4)
    assert read.payload.automation_tool_call_hard_limit == 7
    assert read.payload.tool_failure_retry_limit == 4

    # An explicit null turns the hard limits off (a null is not "omitted").
    off = await run_admin_tool(
        get_admin_tool("update_persona"),
        {
            "persona_id": str(persona.id),
            "tool_call_soft_limit": None,
            "tool_call_hard_limit": None,
            "automation_tool_call_hard_limit": None,
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=_make_confirm_cb(True, []),
    )
    assert off.status == "success"
    assert (
        off.payload.tool_call_hard_limit,
        off.payload.tool_call_soft_limit,
        off.payload.automation_tool_call_hard_limit,
    ) == (None, None, None)


@pytest.mark.asyncio
async def test_update_persona_tool_declined_leaves_the_limits(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    calls: list = []

    result = await _run_and_drain(
        get_admin_tool("update_persona"),
        {"persona_id": str(persona.id), "tool_call_hard_limit": 3},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=_make_confirm_cb(False, calls),
    )

    assert result.status == "declined"
    assert calls
    await db.refresh(persona)
    assert (persona.tool_call_hard_limit, persona.tool_call_soft_limit) == (None, None)


@pytest.mark.asyncio
async def test_update_persona_tool_refuses_a_soft_limit_not_below_the_hard(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)

    result = await _run_and_drain(
        get_admin_tool("update_persona"),
        {"persona_id": str(persona.id), "tool_call_hard_limit": 10, "tool_call_soft_limit": 10},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "fewer tool calls than the hard limit (10)" in result.error


@pytest.mark.asyncio
async def test_delete_persona_tool_confirmed_removes_row(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    persona = await _make_committed_persona(session_factory, model.id)

    tool = get_admin_tool("delete_persona")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"persona_id": str(persona.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload == {"deleted": True, "persona_id": str(persona.id)}

    async with session_factory() as s:
        assert await s.get(Persona, persona.id) is None


@pytest.mark.asyncio
async def test_delete_persona_tool_not_found_returns_clean_error(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("delete_persona")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"persona_id": str(uuid.uuid4())},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "not found" in result.error.lower()


@pytest.mark.asyncio
async def test_delete_persona_tool_declined_via_confirm_cb_deletes_nothing(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    tool = get_admin_tool("delete_persona")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    result = await _run_and_drain(
        tool,
        {"persona_id": str(persona.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls
    assert await db.get(Persona, persona.id) is not None


# ---------------------------------------------------------------------------
# 5. attach_skill_to_persona / detach_skill_from_persona
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_attach_skill_tool_confirmed_creates_attachment(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    persona = await _make_committed_persona(session_factory, model.id)
    skill = await _make_committed_skill(session_factory, model.id)

    tool = get_admin_tool("attach_skill_to_persona")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"persona_id": str(persona.id), "skill_id": str(skill.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.id == skill.id

    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(PersonaSkill).where(
                        PersonaSkill.persona_id == persona.id, PersonaSkill.skill_id == skill.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_detach_skill_tool_confirmed_removes_attachment(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    persona = await _make_committed_persona(session_factory, model.id)
    skill = await _make_committed_skill(session_factory, model.id)
    async with session_factory() as s:
        s.add(PersonaSkill(persona_id=persona.id, skill_id=skill.id))
        await s.commit()

    tool = get_admin_tool("detach_skill_from_persona")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"persona_id": str(persona.id), "skill_id": str(skill.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload == {
        "detached": True,
        "persona_id": str(persona.id),
        "skill_id": str(skill.id),
    }

    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(PersonaSkill).where(
                        PersonaSkill.persona_id == persona.id, PersonaSkill.skill_id == skill.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert rows == []


@pytest.mark.asyncio
async def test_detach_skill_tool_declined_via_confirm_cb_detaches_nothing(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    skill = await _make_skill(db, model=model)
    db.add(PersonaSkill(persona_id=persona.id, skill_id=skill.id))
    await db.flush()

    tool = get_admin_tool("detach_skill_from_persona")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    result = await _run_and_drain(
        tool,
        {"persona_id": str(persona.id), "skill_id": str(skill.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls
    rows = (
        (
            await db.execute(
                select(PersonaSkill).where(
                    PersonaSkill.persona_id == persona.id, PersonaSkill.skill_id == skill.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1


# ---------------------------------------------------------------------------
# 5. attach_automation_to_persona / detach_automation_from_persona
#
# ---------------------------------------------------------------------------


async def _make_blueprint(db: AsyncSession, *, display_name: str = "Test Blueprint") -> Automation:
    blueprint = Automation(user_id=None, display_name=display_name)
    db.add(blueprint)
    await db.flush()
    return blueprint


@pytest.mark.asyncio
async def test_attach_automation_tool_confirmed_creates_attachment(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    async with session_factory() as s:
        persona = Persona(name="Ops")
        s.add(persona)
        blueprint = Automation(user_id=None, display_name="Digest")
        s.add(blueprint)
        await s.flush()
        await set_persona_models(s, persona.id, model.id)
        await s.commit()
        await s.refresh(persona)
        await s.refresh(blueprint)
        persona_id, blueprint_id = persona.id, blueprint.id

    tool = get_admin_tool("attach_automation_to_persona")
    assert tool is not None
    result = await run_admin_tool(
        tool,
        {"persona_id": str(persona_id), "blueprint_id": str(blueprint_id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()
    assert result.status == "success"
    assert result.payload.id == blueprint_id

    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(PersonaAutomation).where(
                        PersonaAutomation.persona_id == persona_id,
                        PersonaAutomation.automation_id == blueprint_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.PERSONA_AUTOMATION_ATTACHED.value,
            )
        )
        assert audit_result.scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_detach_automation_tool_confirmed_removes_attachment(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    async with session_factory() as s:
        persona = Persona(name="Ops2")
        s.add(persona)
        blueprint = Automation(user_id=None, display_name="Digest2")
        s.add(blueprint)
        await s.flush()
        await set_persona_models(s, persona.id, model.id)
        s.add(PersonaAutomation(persona_id=persona.id, automation_id=blueprint.id))
        await s.commit()
        await s.refresh(persona)
        await s.refresh(blueprint)
        persona_id, blueprint_id = persona.id, blueprint.id

    tool = get_admin_tool("detach_automation_from_persona")
    assert tool is not None
    result = await run_admin_tool(
        tool,
        {"persona_id": str(persona_id), "blueprint_id": str(blueprint_id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()
    assert result.status == "success"

    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(PersonaAutomation).where(
                        PersonaAutomation.persona_id == persona_id,
                        PersonaAutomation.automation_id == blueprint_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert rows == []


@pytest.mark.asyncio
async def test_attach_automation_tool_rejects_private_blueprint(db):
    """The tool must refuse an employee's private
    automation exactly like an unknown blueprint id, and get_persona must
    never surface it afterwards."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    employee = await _make_admin_user(db)
    private_blueprint = await _make_blueprint(db, display_name="Private salary reminder")
    private_blueprint.user_id = employee.id
    private_blueprint.persona_id = persona.id  # an owned automation belongs to a persona
    await db.flush()

    tool = get_admin_tool("attach_automation_to_persona")
    assert tool is not None
    result = await run_admin_tool(
        tool,
        {"persona_id": str(persona.id), "blueprint_id": str(private_blueprint.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()
    assert result.status == "error"

    rows = (
        (
            await db.execute(
                select(PersonaAutomation).where(
                    PersonaAutomation.persona_id == persona.id,
                    PersonaAutomation.automation_id == private_blueprint.id,
                )
            )
        )
        .scalars()
        .all()
    )
    assert rows == []

    get_persona_tool = get_admin_tool("get_persona")
    assert get_persona_tool is not None
    detail_result = await _run_and_drain(
        get_persona_tool,
        {"persona_id": str(persona.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    assert detail_result.status == "success"
    assert detail_result.payload.automations == []


@pytest.mark.asyncio
async def test_attach_automation_tool_declined_via_confirm_cb_attaches_nothing(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    blueprint = await _make_blueprint(db)

    tool = get_admin_tool("attach_automation_to_persona")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    result = await _run_and_drain(
        tool,
        {"persona_id": str(persona.id), "blueprint_id": str(blueprint.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )
    assert result.status == "declined"
    assert calls
    rows = (
        (
            await db.execute(
                select(PersonaAutomation).where(
                    PersonaAutomation.persona_id == persona.id,
                    PersonaAutomation.automation_id == blueprint.id,
                )
            )
        )
        .scalars()
        .all()
    )
    assert rows == []
