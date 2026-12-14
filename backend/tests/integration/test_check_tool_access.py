"""``check_tool_access`` — the gate for a tool a persona calls on its own
 — and its chokepoint wiring.

Every clause of the predicate, one at a time:

  1. the persona is connected to the user, enabled and usable by them
     (every persona is shared);
  2. the persona attaches the tool (``persona_servers`` on an enabled
     server: ``tool_names`` NULL through the current manifest, a list
     intersected with it) — OR ``skill_id`` is given, the persona offers
     that enabled skill and the skill declares the tool;
  3. the user's security profile denies neither the server nor the tool.

Then the access chokepoint: a persona-direct call refused at call time emits
``rbac_denied`` and NO ``tool_selected`` (the event is emitted only
after the check allowed the call), writes one step row with a NULL
``skill_name``, and ends the turn with a raw exception.
"""

from __future__ import annotations

import os
import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.exceptions import ProfileDeniedError, RBACDeniedError
from backend.agents.groups.base import PersonaSubagent
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStepStatus,
    TraceEventType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.db.models.identity import User
from backend.db.models.personas import PersonaServer, UserPersona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.rbac.enforce import attached_tools_for_persona, check_tool_access
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    make_persona,
    offer_skill,
)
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


def _manifest(*names: str) -> dict:
    return {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in names]}


async def _model(db: AsyncSession) -> LlmModel:
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://x.example"
    )
    db.add(provider)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:p, pgp_sym_encrypt('k', :key))"
        ),
        {"p": provider.id, "key": DEFAULT_PGCRYPTO_KEY},
    )
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="M")
    db.add(model)
    await db.flush()
    return model


async def _server(db: AsyncSession, *tools: str, enabled: bool = True) -> McpServer:
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example",
        enabled=enabled,
        auth_type="none",
        capability_manifest=_manifest(*tools),
    )
    db.add(server)
    await db.flush()
    return server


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


class _W:
    user: User
    model: LlmModel
    server: McpServer


async def _world(db: AsyncSession):
    w = _W()
    w.model = await _model(db)
    w.server = await _server(db, "t1", "t2")
    w.user = await _user(db)
    persona = await make_persona(db, model_id=w.model.id)
    await connect(db, w.user.id, persona.id)
    return w, persona


async def _skill(db, persona, server, tool: str, *, enabled: bool = True) -> Skill:
    skill = Skill(name=f"s-{uuid.uuid4().hex[:10]}", display_name="S", enabled=enabled)
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool=tool))
    await db.flush()
    if persona is not None:
        await offer_skill(db, persona.id, skill.id)
    return skill


# ---------------------------------------------------------------------------
# The predicate, clause by clause
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_null_attachment_allows_every_manifest_tool_and_nothing_else(db):
    w, persona = await _world(db)
    await attach_server(db, persona.id, w.server.id, None)

    assert await check_tool_access(w.user.id, persona.id, (w.server.id, "t1"), db)
    assert await check_tool_access(w.user.id, persona.id, (w.server.id, "t2"), db)
    denied = await check_tool_access(w.user.id, persona.id, (w.server.id, "not_published"), db)
    assert not denied and denied.denied_by == "persona"
    assert await attached_tools_for_persona(w.user.id, persona.id, db) == {
        w.server.id: {"t1", "t2"}
    }


@pytest.mark.asyncio
async def test_list_attachment_is_intersected_with_the_manifest(db):
    w, persona = await _world(db)
    await attach_server(db, persona.id, w.server.id, ["t1", "gone"])

    assert await check_tool_access(w.user.id, persona.id, (w.server.id, "t1"), db)
    assert not await check_tool_access(w.user.id, persona.id, (w.server.id, "t2"), db)
    # Strict against drift: a listed name that left the manifest is refused.
    assert not await check_tool_access(w.user.id, persona.id, (w.server.id, "gone"), db)


@pytest.mark.asyncio
async def test_no_attachment_is_refused(db):
    w, persona = await _world(db)
    decision = await check_tool_access(w.user.id, persona.id, (w.server.id, "t1"), db)
    assert not decision and decision.denied_by == "persona"


@pytest.mark.asyncio
async def test_a_disabled_server_is_refused(db):
    w, persona = await _world(db)
    await attach_server(db, persona.id, w.server.id, None)
    w.server.enabled = False
    await db.flush()
    assert not await check_tool_access(w.user.id, persona.id, (w.server.id, "t1"), db)
    assert await attached_tools_for_persona(w.user.id, persona.id, db) == {}


@pytest.mark.asyncio
async def test_persona_not_connected_disabled_or_another_users_private_is_refused(db):
    w, persona = await _world(db)
    await attach_server(db, persona.id, w.server.id, None)
    tool = (w.server.id, "t1")
    assert await check_tool_access(w.user.id, persona.id, tool, db)

    # Disabled.
    persona.enabled = False
    await db.flush()
    assert not await check_tool_access(w.user.id, persona.id, tool, db)
    persona.enabled = True
    await db.flush()

    # Disconnected.
    await db.execute(
        delete(UserPersona).where(
            UserPersona.user_id == w.user.id, UserPersona.persona_id == persona.id
        )
    )
    await db.flush()
    assert not await check_tool_access(w.user.id, persona.id, tool, db)
    assert await attached_tools_for_persona(w.user.id, persona.id, db) == {}


@pytest.mark.asyncio
async def test_invoked_personal_skill_clause(db):
    """A PERSONAL skill is offered only by its home persona and
    only to its owner — the invoked-skill clause allows the tool for the
    owner under the home persona and refuses a colleague on the same persona
    and the owner under any other persona."""
    from backend.tests.fixtures.persona_access import make_personal_skill

    w, persona = await _world(db)
    other_server = await _server(db, "s_tool")
    tool = (other_server.id, "s_tool")
    skill = await make_personal_skill(db, w.user.id, persona.id)
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=other_server.id, mcp_tool="s_tool"))
    await db.flush()
    colleague = await _user(db)
    await connect(db, colleague.id, persona.id)
    elsewhere = await make_persona(db, model_id=w.model.id)
    await connect(db, w.user.id, elsewhere.id)

    assert await check_tool_access(w.user.id, persona.id, tool, db, skill_id=skill.id)
    assert not await check_tool_access(colleague.id, persona.id, tool, db, skill_id=skill.id)
    assert not await check_tool_access(w.user.id, elsewhere.id, tool, db, skill_id=skill.id)


@pytest.mark.asyncio
async def test_invoked_skill_clause(db):
    """Not attached, but the invoked skill — offered by the persona, enabled
    — declares the tool: allowed. Each half of that clause, broken alone,
    refuses."""
    w, persona = await _world(db)
    other_server = await _server(db, "s_tool")
    tool = (other_server.id, "s_tool")
    skill = await _skill(db, persona, other_server, "s_tool")

    assert not await check_tool_access(w.user.id, persona.id, tool, db)
    assert await check_tool_access(w.user.id, persona.id, tool, db, skill_id=skill.id)

    # The skill does not declare this tool.
    assert not await check_tool_access(
        w.user.id, persona.id, (w.server.id, "t1"), db, skill_id=skill.id
    )
    # The persona does not offer the skill.
    unoffered = await _skill(db, None, other_server, "s_tool")
    assert not await check_tool_access(w.user.id, persona.id, tool, db, skill_id=unoffered.id)
    # The skill is disabled.
    skill.enabled = False
    await db.flush()
    assert not await check_tool_access(w.user.id, persona.id, tool, db, skill_id=skill.id)


@pytest.mark.asyncio
async def test_profile_denies_the_tool_or_the_server(db):
    w, persona = await _world(db)
    await attach_server(db, persona.id, w.server.id, None)
    await assign_profile(db, w.user.id, name="no-t2", tools={(w.server.id, "t2"): "deny"})

    assert await check_tool_access(w.user.id, persona.id, (w.server.id, "t1"), db)
    decision = await check_tool_access(w.user.id, persona.id, (w.server.id, "t2"), db)
    assert not decision
    assert decision.denied_by == "profile"
    assert decision.profile_name == "no-t2"


@pytest.mark.asyncio
async def test_profile_denying_the_server_refuses_every_attached_tool(db):
    w, persona = await _world(db)
    await attach_server(db, persona.id, w.server.id, None)
    await assign_profile(db, w.user.id, name="no-server", servers={w.server.id: "deny"})
    for tool in ("t1", "t2"):
        decision = await check_tool_access(w.user.id, persona.id, (w.server.id, tool), db)
        assert decision.denied_by == "profile"


# ---------------------------------------------------------------------------
# The chokepoint: denied at call time -> no tool_selected
# ---------------------------------------------------------------------------


async def _events(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AgentTraceEvent]:
    await drain_pending_writes()
    return list(
        (
            await db.execute(
                select(AgentTraceEvent)
                .where(AgentTraceEvent.audit_event_id == audit_event_id)
                .order_by(AgentTraceEvent.sequence)
            )
        )
        .scalars()
        .all()
    )


async def _steps(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AuditToolCallStep]:
    await drain_pending_writes()
    return list(
        (
            await db.execute(
                select(AuditToolCallStep).where(
                    AuditToolCallStep.audit_tool_call_id == audit_event_id
                )
            )
        )
        .scalars()
        .all()
    )


async def _run_with_side_effect(db, w, persona, side_effect) -> uuid.UUID:
    """A persona-direct run whose model calls t1 — *side_effect* runs after
    the tool set was built and before the call reaches the chokepoint."""
    n = [0]

    async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n[0] += 1
        if n[0] == 1:
            await side_effect()
            return ModelResponse(parts=[ToolCallPart(tool_name="t1", args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    async def _mcp(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("a denied call must never be dispatched")

    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp),
    ):
        await PersonaSubagent(persona.id, None).run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="use t1",
            db=db,
        )
    return audit_event_id


@pytest.mark.asyncio
async def test_tool_detached_mid_turn_is_refused_without_tool_selected(db):
    w, persona = await _world(db)
    await attach_server(db, persona.id, w.server.id, ["t1"])

    async def _detach():
        await db.execute(delete(PersonaServer).where(PersonaServer.persona_id == persona.id))
        await db.flush()

    with pytest.raises(RBACDeniedError) as exc_info:
        await _run_with_side_effect(db, w, persona, _detach)
    assert exc_info.value.skill_name is None
    assert exc_info.value.persona_name == persona.name

    # The exception escaped before the id came back — read it from the steps.
    await drain_pending_writes()
    steps = list(
        (
            await db.execute(
                select(AuditToolCallStep).where(AuditToolCallStep.skill_group == persona.name)
            )
        )
        .scalars()
        .all()
    )
    assert [(s.skill_name, s.mcp_tool, s.status) for s in steps] == [
        (None, "t1", AuditStepStatus.RBAC_DENIED.value)
    ]
    events = await _events(db, steps[0].audit_tool_call_id)
    types = [e.event_type for e in events]
    assert TraceEventType.TOOL_SELECTED.value not in types
    assert TraceEventType.TOOL_CALLED.value not in types
    denied = [e for e in events if e.event_type == TraceEventType.RBAC_DENIED.value]
    assert [e.payload for e in denied] == [{"persona_name": persona.name}]


@pytest.mark.asyncio
async def test_profile_assigned_mid_turn_is_refused_without_tool_selected(db):
    w, persona = await _world(db)
    await attach_server(db, persona.id, w.server.id, ["t1"])

    async def _assign():
        await assign_profile(db, w.user.id, name="late", tools={(w.server.id, "t1"): "deny"})

    with pytest.raises(ProfileDeniedError):
        await _run_with_side_effect(db, w, persona, _assign)

    await drain_pending_writes()
    steps = list(
        (
            await db.execute(
                select(AuditToolCallStep).where(AuditToolCallStep.skill_group == persona.name)
            )
        )
        .scalars()
        .all()
    )
    assert [(s.skill_name, s.status) for s in steps] == [(None, AuditStepStatus.RBAC_DENIED.value)]
    events = await _events(db, steps[0].audit_tool_call_id)
    types = [e.event_type for e in events]
    assert TraceEventType.TOOL_SELECTED.value not in types
    denied = [e for e in events if e.event_type == TraceEventType.RBAC_DENIED.value]
    assert [e.payload for e in denied] == [
        {"persona_name": persona.name, "reason": "security_profile"}
    ]


@pytest.mark.asyncio
async def test_allowed_call_emits_tool_selected_after_the_check(db):
    w, persona = await _world(db)
    await attach_server(db, persona.id, w.server.id, ["t1"])
    n = [0]

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n[0] += 1
        if n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="t1", args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    async def _mcp(*args: Any, **kwargs: Any) -> str:
        return "ok"

    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp),
    ):
        result = await PersonaSubagent(persona.id, None).run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="use t1",
            db=db,
        )
    assert result.final_text == "done"
    assert result.calls[0].skill_name is None
    events = await _events(db, audit_event_id)
    types = [e.event_type for e in events]
    assert types[:2] == [TraceEventType.TOOL_SELECTED.value, TraceEventType.RBAC_CHECK.value]
    assert events[0].payload == {
        "persona_name": persona.name,
        "mcp_server": w.server.display_name,
        "mcp_tool": "t1",
    }
    steps = await _steps(db, audit_event_id)
    assert [(s.skill_name, s.status) for s in steps] == [(None, AuditStepStatus.SUCCESS.value)]
