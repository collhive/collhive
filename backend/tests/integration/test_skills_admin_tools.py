"""Integration tests for the Skills domain's Admin Control tools.

Mirrors ``test_admin_control_tools.py``'s section 7 (the three mutating
automation-block tools) plus its read-tool coverage, scoped to the Skills
domain: ``list_skills`` / ``get_skill`` (read) and ``create_skill`` /
``update_skill`` / ``delete_skill`` (mutating, confirm-gated).

No LLM/agent loop involved — calls ``run_admin_tool`` directly, same as the
automation-blocks tool tests.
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
    TraceEventType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AdminAction, AgentTraceEvent
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.tests.fixtures.persona_access import set_persona_models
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
# Session factory for committed reads/writes (mutating-tool tests)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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


async def _make_group(db: AsyncSession) -> Persona:
    """A persona (skill groups are gone)."""
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
    db.add(model)
    await db.flush()
    group = Persona(name=f"persona-{uuid.uuid4()}")
    db.add(group)
    await db.flush()
    await set_persona_models(db, group.id, model.id)
    return group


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
) -> Skill:
    if mcp_server_id is None:
        mcp_server_id = (await _make_mcp_server(db)).id
    skill = Skill(
        name=f"skill-{uuid.uuid4()}",
        display_name=display_name,
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=mcp_server_id, mcp_tool="test-tool"))
    await db.flush()
    return skill


async def _make_committed_group_and_server(
    session_factory: async_sessionmaker,
) -> tuple[uuid.UUID, uuid.UUID]:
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
        await s.flush()
        group = Persona(name=f"persona-{uuid.uuid4()}")
        s.add(group)
        server = McpServer(
            display_name=f"Server {uuid.uuid4().hex[:8]}",
            base_url="https://example.com/mcp",
            auth_type="none",
        )
        s.add(server)
        await s.flush()
        await set_persona_models(s, group.id, model.id)
        await s.commit()
        await s.refresh(group)
        await s.refresh(server)
        return group.id, server.id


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


async def _trace_rows(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AgentTraceEvent]:
    result = await db.execute(
        select(AgentTraceEvent)
        .where(AgentTraceEvent.audit_event_id == audit_event_id)
        .order_by(AgentTraceEvent.sequence)
    )
    return [r[0] for r in result.all()]


# ---------------------------------------------------------------------------
# 1. Read tools: list_skills / get_skill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_skills_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    skill_a = await _make_skill(db, display_name="Alpha")
    skill_b = await _make_skill(db, display_name="Beta")

    tool = get_admin_tool("list_skills")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    ids = {s.id for s in result.payload}
    assert skill_a.id in ids
    assert skill_b.id in ids

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].actor == "admin_agent"
    assert rows[0].event_type == TraceEventType.TOOL_RESULT
    assert rows[0].payload["tool"] == "list_skills"
    assert rows[0].payload["status"] == "success"


@pytest.mark.asyncio
async def test_get_skill_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    skill = await _make_skill(db, display_name="Fetch Me")

    tool = get_admin_tool("get_skill")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {"skill_id": str(skill.id)}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    assert result.payload.id == skill.id
    assert result.payload.display_name == "Fetch Me"

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].payload["tool"] == "get_skill"
    assert rows[0].payload["status"] == "success"


@pytest.mark.asyncio
async def test_get_skill_unknown_id_returns_clean_error_result(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("get_skill")
    assert tool is not None

    unknown_id = uuid.uuid4()
    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {"skill_id": str(unknown_id)}, actor=admin, audit_ctx=ctx)

    assert result.status == "error"
    assert result.payload is None
    assert "not found" in result.error.lower()

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].event_type == TraceEventType.ERROR
    assert rows[0].payload["status"] == "error"


def test_real_skills_read_tools_do_not_declare_on_success_ui():
    """Reads must never auto-navigate."""
    list_tool = get_admin_tool("list_skills")
    get_tool = get_admin_tool("get_skill")
    assert list_tool is not None
    assert get_tool is not None
    assert list_tool.on_success_ui is None
    assert get_tool.on_success_ui is None


# ---------------------------------------------------------------------------
# 2. Registration: the three mutating skills tools
# ---------------------------------------------------------------------------


def test_mutating_skills_tools_are_registered_mutating():
    for name in ("create_skill", "update_skill", "delete_skill"):
        tool = get_admin_tool(name)
        assert tool is not None, f"{name} must be registered"
        assert tool.mutating is True, f"{name} must be mutating=True"


def test_create_skill_tool_declares_on_success_ui_navigate_to_skills_page():
    tool = get_admin_tool("create_skill")
    assert tool is not None
    assert tool.on_success_ui is not None
    assert tool.on_success_ui == UiEffect(
        navigate="/admin/automations/skills", focus=Ref("result.id")
    )


# ---------------------------------------------------------------------------
# 3. create_skill: confirmed executes via service + dual audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_skill_tool_confirmed_executes_via_service_and_dual_audits(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    group_id, server_id = await _make_committed_group_and_server(session_factory)
    tool = get_admin_tool("create_skill")
    assert tool is not None

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    before = asyncio.all_tasks()
    result = await run_admin_tool(
        tool,
        {
            "display_name": "Confirmed New Skill",
            "persona_id": str(group_id),
            "tools": [{"mcp_server_id": str(server_id), "mcp_tool": "do-thing"}],
        },
        actor=admin,
        audit_ctx=ctx,
        confirmed=True,
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.status == "success"
    assert result.payload.display_name == "Confirmed New Skill"
    # persona_id attaches the new skill to that persona.
    assert [p.id for p in result.payload.personas] == [group_id]
    new_skill_id = result.payload.id

    async with session_factory() as s:
        persisted = await s.get(Skill, new_skill_id)
        assert persisted is not None
        assert persisted.display_name == "Confirmed New Skill"

        trace_rows = await _trace_rows(s, audit_event_id)
        assert len(trace_rows) == 1
        assert trace_rows[0].event_type == TraceEventType.TOOL_RESULT
        assert trace_rows[0].payload["status"] == "success"
        assert trace_rows[0].payload["tool"] == "create_skill"

        action_rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.SKILL_CONFIRMED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(action_rows) == 1
        assert action_rows[0].confirmed_payload["id"] == str(new_skill_id)
        assert action_rows[0].status == "confirmed"


@pytest.mark.asyncio
async def test_create_skill_tool_declares_expects_and_multi_server_tools(session_factory):
    """The Admin Control tools reach everything the
    admin editor can — the multi-tool declared set (across servers) and
    ``expects``. Thin pass-throughs over ``SkillCreate``, but verified
    rather than assumed."""
    admin = await _make_committed_admin_user(session_factory)
    group_id, server_a = await _make_committed_group_and_server(session_factory)
    async with session_factory() as s:
        server_b = McpServer(
            display_name=f"Server B {uuid.uuid4().hex[:8]}",
            base_url="https://example.com/mcp-b",
            auth_type="none",
        )
        s.add(server_b)
        await s.commit()
        await s.refresh(server_b)
        server_b_id = server_b.id

    tool = get_admin_tool("create_skill")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {
            "display_name": "Book a meeting",
            "expects": "attendees and a rough time frame",
            "persona_id": str(group_id),
            "tools": [
                {"mcp_server_id": str(server_a), "mcp_tool": "freebusy.query"},
                {"mcp_server_id": str(server_b_id), "mcp_tool": "events.insert"},
            ],
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.expects == "attendees and a rough time frame"
    server_ids = {t.mcp_server_id for t in result.payload.tools}
    assert server_ids == {server_a, server_b_id}


@pytest.mark.asyncio
async def test_create_skill_tool_declined_via_confirm_cb_creates_nothing(db):
    admin = await _make_admin_user(db)
    group = await _make_group(db)
    server = await _make_mcp_server(db)
    tool = get_admin_tool("create_skill")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    before_count = (await db.execute(select(func.count()).select_from(Skill))).scalar_one()

    result = await _run_and_drain(
        tool,
        {
            "display_name": "Should Never Exist",
            "persona_id": str(group.id),
            "tools": [{"mcp_server_id": str(server.id), "mcp_tool": "do-thing"}],
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"

    after_count = (await db.execute(select(func.count()).select_from(Skill))).scalar_one()
    assert after_count == before_count

    action_rows = (
        (await db.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
        .scalars()
        .all()
    )
    assert action_rows == []


# ---------------------------------------------------------------------------
# 4. update_skill / delete_skill: confirmed executes via service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_skill_tool_confirmed_partial_patch(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    group_id, server_id = await _make_committed_group_and_server(session_factory)
    async with session_factory() as s:
        skill = Skill(
            name=f"skill-{uuid.uuid4()}",
            display_name="Original Name",
        )
        s.add(skill)
        await s.flush()
        s.add(SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool="tool"))
        await s.commit()
        await s.refresh(skill)
        skill_id = skill.id

    tool = get_admin_tool("update_skill")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"skill_id": str(skill_id), "expects": "a date range"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.expects == "a date range"
    assert result.payload.display_name == "Original Name"  # untouched field preserved

    async with session_factory() as s:
        refreshed = await s.get(Skill, skill_id)
        assert refreshed.expects == "a date range"
        assert refreshed.display_name == "Original Name"


@pytest.mark.asyncio
async def test_update_skill_tool_replaces_tools_and_sets_expects(session_factory):
    """``update_skill`` reaches ``expects`` and can replace the declared
    tool set, mirroring ``SkillUpdate.tools`` semantics exactly (whole-set
    replace, not a delta)."""
    admin = await _make_committed_admin_user(session_factory)
    group_id, server_id = await _make_committed_group_and_server(session_factory)
    async with session_factory() as s:
        skill = Skill(
            name=f"skill-{uuid.uuid4()}",
            display_name="Original Name",
        )
        s.add(skill)
        await s.flush()
        s.add(SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool="old-tool"))
        await s.commit()
        await s.refresh(skill)
        skill_id = skill.id

    tool = get_admin_tool("update_skill")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {
            "skill_id": str(skill_id),
            "expects": "a date range",
            "tools": [{"mcp_server_id": str(server_id), "mcp_tool": "new-tool"}],
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.expects == "a date range"
    assert [t.mcp_tool for t in result.payload.tools] == ["new-tool"]


@pytest.mark.asyncio
async def test_update_skill_tool_preserves_explicit_override_when_resent(session_factory):
    """Regression guard for the assistant path of ``update_skill``: its own tool
    description tells the assistant to repeat a kept tool's EXISTING ``mutating``
    value explicitly when resending the whole-set replace, or the override is
    silently destroyed (as it would be from the UI). This proves the underlying
    mechanism preserves it when that documented protocol is followed, through the
    SAME entry point (``run_admin_tool`` -> the registered ``update_skill`` tool)
    the assistant uses, not just the service function directly."""
    admin = await _make_committed_admin_user(session_factory)
    group_id, server_id = await _make_committed_group_and_server(session_factory)
    async with session_factory() as s:
        skill = Skill(
            name=f"skill-{uuid.uuid4()}",
            display_name="Original Name",
        )
        s.add(skill)
        await s.flush()
        s.add(
            SkillTool(
                skill_id=skill.id,
                mcp_server_id=server_id,
                mcp_tool="events.insert",
                mutating=True,
            )
        )
        await s.commit()
        await s.refresh(skill)
        skill_id = skill.id

    tool = get_admin_tool("update_skill")
    assert tool is not None

    # An "ordinary edit" (rename) that ALSO resends the tool set (a real
    # assistant following the whole-set-replace contract does this every
    # time), with the existing override repeated EXPLICITLY and unchanged —
    # per the corrected tool description.
    result = await run_admin_tool(
        tool,
        {
            "skill_id": str(skill_id),
            "display_name": "Renamed via Assistant",
            "tools": [
                {"mcp_server_id": str(server_id), "mcp_tool": "events.insert", "mutating": True}
            ],
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.display_name == "Renamed via Assistant"
    assert result.payload.tools[0].mutating is True, (
        "explicit override must survive an unrelated edit reached via the admin tool"
    )


@pytest.mark.asyncio
async def test_update_skill_tool_echoing_existing_null_stays_unclassified(session_factory):
    """Since the editor has no
    override control, every tool it declares carries ``mutating IS NULL`` —
    the state the corrected tool description explicitly tells the assistant
    to ECHO (not omit) for a kept tool. Proves that following that
    instruction — resending 'mutating': null for a tool whose stored value
    is already null, alongside an unrelated edit — leaves it null (resolved
    live at dispatch), rather than the key being omitted and a live
    inference getting cached/frozen onto the row.

    The server's manifest deliberately marks ``events.insert`` as
    INFERRABLE-mutating (``readOnlyHint: False``) — if explicit ``null``
    were ever mishandled as an omitted key, ``_build_skill_tool_rows``
    would infer THIS value (``True``) and cache it, which this test would
    catch; a manifest with no annotations at all would make "stayed null"
    and "got re-inferred to null" indistinguishable.
    """
    admin = await _make_committed_admin_user(session_factory)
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
        await s.flush()
        group = Persona(name=f"persona-{uuid.uuid4()}")
        s.add(group)
        server = McpServer(
            display_name=f"Server {uuid.uuid4().hex[:8]}",
            base_url="https://example.com/mcp",
            auth_type="none",
            capability_manifest={
                "tools": [{"name": "events.insert", "annotations": {"readOnlyHint": False}}]
            },
        )
        s.add(server)
        await s.flush()
        await set_persona_models(s, group.id, model.id)
        skill = Skill(
            name=f"skill-{uuid.uuid4()}",
            display_name="Original Name",
        )
        s.add(skill)
        await s.flush()
        s.add(
            SkillTool(
                skill_id=skill.id,
                mcp_server_id=server.id,
                mcp_tool="events.insert",
                mutating=None,
            )
        )
        await s.commit()
        await s.refresh(skill)
        await s.refresh(server)
        skill_id = skill.id
        server_id = server.id

    tool = get_admin_tool("update_skill")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {
            "skill_id": str(skill_id),
            "display_name": "Renamed via Assistant, Still Unclassified",
            "tools": [
                {"mcp_server_id": str(server_id), "mcp_tool": "events.insert", "mutating": None}
            ],
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.tools[0].mutating is None, (
        "echoing an existing null override must stay null, not get cached from a live "
        "inference the way an OMITTED key would"
    )


@pytest.mark.asyncio
async def test_delete_skill_tool_confirmed_removes_row(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    group_id, server_id = await _make_committed_group_and_server(session_factory)
    async with session_factory() as s:
        skill = Skill(
            name=f"skill-{uuid.uuid4()}",
            display_name="Doomed Skill",
        )
        s.add(skill)
        await s.flush()
        s.add(SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool="tool"))
        await s.commit()
        await s.refresh(skill)
        skill_id = skill.id

    tool = get_admin_tool("delete_skill")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"skill_id": str(skill_id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload == {"deleted": True, "skill_id": str(skill_id)}

    async with session_factory() as s:
        assert await s.get(Skill, skill_id) is None


@pytest.mark.asyncio
async def test_delete_skill_tool_not_found_returns_clean_error(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("delete_skill")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"skill_id": str(uuid.uuid4())},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "not found" in result.error.lower()


@pytest.mark.asyncio
async def test_delete_skill_tool_declined_via_confirm_cb_deletes_nothing(db):
    admin = await _make_admin_user(db)
    skill = await _make_skill(db)
    tool = get_admin_tool("delete_skill")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    result = await _run_and_drain(
        tool,
        {"skill_id": str(skill.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"
    assert await db.get(Skill, skill.id) is not None


# ---------------------------------------------------------------------------
# Parity — Skills v2 fields
# ---------------------------------------------------------------------------


def test_create_and_update_skill_tool_schemas_offer_instructions_not_routing_description():
    """The model-facing JSON schema of both tools offers ``instructions`` —
    what the admin editor can set, the assistant can set too — and no
    longer ``routing_description`` (dropped by migration 0117)."""
    for name in ("create_skill", "update_skill"):
        tool = get_admin_tool(name)
        assert tool is not None
        props = tool.input_model.model_json_schema()["properties"]
        assert "instructions" in props, name
        assert "routing_description" not in props, name
        assert "routing_description" not in tool.description, name


@pytest.mark.asyncio
async def test_create_skill_tool_sets_instructions(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    group_id, server_id = await _make_committed_group_and_server(session_factory)
    tool = get_admin_tool("create_skill")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {
            "display_name": "Triage tickets",
            "instructions": "Label every ticket with a priority.",
            "persona_id": str(group_id),
            "tools": [{"mcp_server_id": str(server_id), "mcp_tool": "tickets.list"}],
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.instructions == "Label every ticket with a priority."
    async with session_factory() as s:
        row = await s.get(Skill, result.payload.id)
        assert row.instructions == "Label every ticket with a priority."


@pytest.mark.asyncio
async def test_update_skill_tool_sets_instructions_and_refuses_routing_description(
    session_factory,
):
    admin = await _make_committed_admin_user(session_factory)
    group_id, server_id = await _make_committed_group_and_server(session_factory)
    async with session_factory() as s:
        skill = Skill(
            name=f"skill-{uuid.uuid4()}",
            display_name="Original Name",
            instructions="Old instructions.",
        )
        s.add(skill)
        await s.flush()
        s.add(SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool="tool"))
        await s.commit()
        skill_id = skill.id

    tool = get_admin_tool("update_skill")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"skill_id": str(skill_id), "instructions": "New instructions."},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()
    assert result.status == "success"
    assert result.payload.instructions == "New instructions."

    # The retired field is refused by name, nothing changes.
    result = await run_admin_tool(
        tool,
        {
            "skill_id": str(skill_id),
            "display_name": "Renamed",
            "routing_description": "New routing.",
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()
    assert result.status == "error"
    assert "routing_description" in (result.error or "")

    async with session_factory() as s:
        row = await s.get(Skill, skill_id)
        assert (row.instructions, row.display_name) == ("New instructions.", "Original Name")
