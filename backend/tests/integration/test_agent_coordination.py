"""Integration tests for the Supervisor-Subagent coordination system.

Tests verify routing, skill visibility, access enforcement, and trace event
sequencing.

The native tool loop replaced the single-shot structured-output skill-selection
call with a native pydantic-ai tool loop — skills are registered as real
``Tool`` objects and the model drives the loop itself. Tests that exercise the
subagent's own tool-dispatch behavior now use a real ``Agent`` + pydantic-ai
``FunctionModel`` (a fake model function, real engine) instead of mocking the
``Agent`` class wholesale, since mocking ``Agent`` away would skip the real
tool-execution machinery entirely (including the access/dispatch wrapper). See
backend/tests/integration/test_multi_step_subagent.py for
the dedicated multi-call engine tests (access-per-call, autonomy-per-call, the
5-call cap, the request_limit trap, step-row auditing, position monotonicity).

a turn goes to a persona — with one selected
persona no routing call at all, with several the Supervisor picks one
(``route(persona_id)``) or asks which — and runs in
``PersonaSubagent(persona_id, None)`` with the persona's attached tools, or
``PersonaSubagent(persona_id, skill_id)`` for an employee-invoked skill.
``test_persona_routing.py`` drives the dispatch end to end.

"""

import json
import os
import uuid
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.groups.base import NoSkillsConfiguredError, PersonaSubagent, RBACDeniedError
from backend.agents.supervisor import PersonaSelectionRequiredError, Supervisor
from backend.agents.supervisor import RBACDeniedError as SupervisorRBACDeniedError
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.conversations import Conversation
from backend.db.models.governance import AgentTraceEvent
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.services import _supervisor
from backend.tests.fixtures.model_lists import set_skill_models, set_system_models
from backend.tests.fixtures.persona_access import (
    connect,
    conversation_selecting,
    grant_via_persona,
    make_persona,
    offer_skill,
)
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY


# ---------------------------------------------------------------------------
# Local stubs for dynamically-constructed pydantic output models.
# _RouteToSkill mirrors the .skill_name interface of the dynamic
# _RouteToSkill model built by _build_route_model. _Clarify is a real static
# class in backend.agents.supervisor.
# ---------------------------------------------------------------------------


@dataclass
class _RouteToSkill:
    """Stub that matches the .skill_name interface of the dynamic _RouteToSkill model."""

    skill_name: str
    action: str = "route"


def _mock_run_result(output: Any) -> AsyncMock:
    """Return an AsyncMock run-result whose all_messages() is synchronous (returns []).

    pydantic-ai's RunResult.all_messages() is a plain (sync) method.  Using a bare
    AsyncMock makes every attribute an AsyncMock too, so calling all_messages() yields
    a coroutine instead of a list.  This helper pins all_messages to a sync MagicMock.
    """
    result = AsyncMock()
    result.output = output
    result.all_messages = MagicMock(return_value=[])
    return result


def _one_shot_tool_call_fn(tool_name: str, args: dict | None = None):
    """FunctionModel fn: call *tool_name* once with *args*, then finish with text.

    Drives a real subagent tool-loop Agent through exactly one successful call
    — the multi-step engine's single-call regression case.
    """
    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=args or {})])
        return ModelResponse(parts=[TextPart(content="done")])

    return model_fn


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
# Helpers
# ---------------------------------------------------------------------------


async def _make_provider(db: AsyncSession) -> LlmProvider:
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"test-provider-{uuid.uuid4()}",
        base_url="https://example.com",
    )
    db.add(provider)
    await db.flush()
    await _make_credential(db, provider.id)
    return provider


async def _make_model(db: AsyncSession, provider_id: uuid.UUID) -> LlmModel:
    model = LlmModel(
        provider_id=provider_id,
        model_identifier="test-model",
        display_name="Test Model",
    )
    db.add(model)
    await db.flush()
    return model


async def _make_credential(db: AsyncSession, provider_id: uuid.UUID) -> None:
    """Create an encrypted provider credential."""
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:provider_id, pgp_sym_encrypt(:api_key, :key))"
        ),
        {"provider_id": provider_id, "api_key": "test-api-key", "key": KEY},
    )


async def _make_group(db: AsyncSession, model_id: uuid.UUID, name: str = None) -> Persona:
    """A persona on *model_id* (skill groups are gone; the
    helper keeps its legacy name so the tests below read unchanged: a
    "group" here is the persona the skills are offered by)."""
    return await make_persona(db, model_id=model_id, name=name)


async def _make_skill(
    db: AsyncSession,
    group_id: uuid.UUID,
    server_id: uuid.UUID,
    name: str = None,
    enabled: bool = True,
    skill_model_id: uuid.UUID = None,
) -> Skill:
    skill = Skill(
        name=name or f"skill-{uuid.uuid4()}",
        display_name="Test Skill",
        enabled=enabled,
    )
    db.add(skill)
    await db.flush()
    if skill_model_id is not None:
        await set_skill_models(db, skill.id, skill_model_id)
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool="test_tool"))
    await db.flush()
    # *group_id* is the offering persona's id (see ``_make_group``).
    await offer_skill(db, group_id, skill.id)
    return skill


async def _make_mcp_server(
    db: AsyncSession, display_name: str | None = None, enabled: bool = True
) -> McpServer:
    server = McpServer(
        display_name=display_name or f"Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=enabled,
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    return server


async def _make_role_user(db: AsyncSession) -> User:
    await db.flush()

    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _set_supervisor_model(db: AsyncSession, model_id: uuid.UUID) -> None:
    config = await db.get(SystemConfig, 1)
    if config is None:
        config = SystemConfig(id=1)
        db.add(config)
    await db.flush()
    await set_system_models(db, "supervisor", model_id)


async def _connected_conversation(
    db: AsyncSession, user: User, group: Persona
) -> tuple[Persona, Conversation]:
    """Connect *user* to *group* (a persona, see ``_make_group``) and return
    (persona, a conversation selecting it)."""
    await connect(db, user.id, group.id)
    return group, await conversation_selecting(db, user.id, group.id)


async def _get_trace_events(db: AsyncSession, audit_event_id: uuid.UUID) -> list:
    result = await db.execute(
        select(AgentTraceEvent)
        .where(AgentTraceEvent.audit_event_id == audit_event_id)
        .order_by(AgentTraceEvent.sequence)
    )
    return list(result.scalars().all())


async def _async_iter(items):
    for item in items:
        yield item


def _make_trace_writer(db: AsyncSession):
    """Return a write_trace_event function that writes directly to the test session."""

    def write_trace_event_sync(
        audit_event_id: uuid.UUID, sequence: int, event_type, actor: str, payload=None
    ) -> None:
        # Instead of scheduling a background task, write directly to the session
        # This ensures the event is visible immediately in tests
        db.add(
            AgentTraceEvent(
                audit_event_id=audit_event_id,
                sequence=sequence,
                event_type=event_type.value if hasattr(event_type, "value") else event_type,
                actor=actor,
                payload=payload,
            )
        )

    return write_trace_event_sync


def _capturing_agent(sink: list):
    """Stand-in for ``backend.agents.groups.base.Agent`` that records the
    registered tools, then builds the real Agent."""

    def _capture_agent(model_arg, *, tools=(), **kwargs):
        sink.extend(tools)
        from pydantic_ai import Agent

        return Agent(model_arg, tools=tools, **kwargs)

    return _capture_agent


def _stub_subagent_result(skill: Skill, server: McpServer):
    from backend.agents.groups.base import SubagentRunResult, SubagentToolCall

    stub_call = SubagentToolCall(
        skill_name=skill.name,
        mcp_server_name=server.display_name,
        mcp_tool="test_tool",
        arguments={},
        tool_result="mcp result",
    )
    return SubagentRunResult(
        tool_result="mcp result",
        skill_name=skill.name,
        mcp_server_name=server.display_name,
        mcp_tool="test_tool",
        arguments={},
        next_sequence=10,
        calls=[stub_call],
        final_text="persona answer",
    )


def _stream_synthesis(mock_agent: AsyncMock) -> None:
    """Agent.run_stream() is used for synthesis (free-text streaming)."""
    mock_stream_result = MagicMock()
    mock_stream_result.stream_text = MagicMock(return_value=_async_iter(["synthesized response"]))
    mock_ctx = AsyncMock()
    mock_ctx.__aenter__.return_value = mock_stream_result
    mock_agent.run_stream = MagicMock(return_value=mock_ctx)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_selected_persona_runs_its_own_run_with_no_routing(db):
    """One selected persona — no routing model is built at
    all; the persona's OWN run (``PersonaSubagent(persona, None)``) answers.

    PersonaSubagent is stubbed wholesale (its own dispatch is covered in
    test_multi_step_subagent.py and test_persona_routing.py)."""
    provider = await _make_provider(db)
    supervisor_model = await _make_model(db, provider.id)
    group = await _make_group(db, supervisor_model.id, name="finance")
    server = await _make_mcp_server(db, display_name="salesforce")
    skill = await _make_skill(db, group.id, server.id)
    user = await _make_role_user(db)
    await _set_supervisor_model(db, supervisor_model.id)
    persona, conversation = await _connected_conversation(db, user, group)

    with (
        patch("backend.agents.supervisor.Agent") as mock_agent_class,
        patch("backend.agents.supervisor.PersonaSubagent") as mock_subagent_cls,
        patch("backend.agents.supervisor.write_trace_event", side_effect=_make_trace_writer(db)),
    ):
        mock_subagent_instance = AsyncMock()
        mock_subagent_instance.run.return_value = _stub_subagent_result(skill, server)
        mock_subagent_cls.return_value = mock_subagent_instance

        result = await Supervisor().run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=1,
            message="I need help with financial data",
            db=db,
            conversation_id=conversation.id,
        )

    mock_agent_class.assert_not_called()
    mock_subagent_cls.assert_called_once_with(persona.id, None, None)
    assert result.persona_id == persona.id
    assert result.persona_name == "finance"
    assert result.response == "persona answer"


@pytest.mark.asyncio
async def test_subagent_registers_only_its_routed_skill(db):
    """A PersonaSubagent run for skill A registers A's tool only — not a
    sibling skill the same persona also offers, and not another persona's
    skill. The model attempts the sibling by name; it is not registered, so
    pydantic-ai rejects it as an unknown tool rather than dispatching it.
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)

    group_a = await _make_group(db, model.id, name="group_a")
    group_b = await _make_group(db, model.id, name="group_b")

    server = await _make_mcp_server(db)

    skill_a = await _make_skill(db, group_a.id, server.id, name="skill_a")
    await _make_skill(db, group_a.id, server.id, name="skill_a_sibling")
    await _make_skill(db, group_b.id, server.id, name="skill_b")

    user = await _make_role_user(db)
    persona_a = await grant_via_persona(db, user_id=user.id, persona_id=group_a.id)
    await grant_via_persona(db, user_id=user.id, persona_id=group_b.id)

    subagent = PersonaSubagent(persona_a.id, skill_a.id)

    captured_tools: list = []

    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="skill_a_sibling", args={})])
        if call_n[0] == 2:
            return ModelResponse(parts=[ToolCallPart(tool_name="skill_a", args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    mcp_calls: list = []

    async def mock_mcp_result(*args, **kwargs):
        mcp_calls.append((args, kwargs))
        return "result"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.Agent", side_effect=_capturing_agent(captured_tools)),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mock_mcp_result),
    ):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=1,
            message="test",
            db=db,
        )

    assert result.skill_name == "skill_a"
    assert [c.skill_name for c in result.calls] == ["skill_a"]
    assert len(mcp_calls) == 1
    assert {t.name for t in captured_tools if t.name != "read_more"} == {"skill_a"}


@pytest.mark.asyncio
async def test_disabled_skill_run_refused_at_registration(db):
    """A disabled skill is never registered as a tool: a PersonaSubagent run
    built for it (the Supervisor never builds one — a disabled skill is not
    in the choice set) is refused by ``_load``'s registration-time backstop
    with NoSkillsConfiguredError, before any model is resolved.

    Inverted from the legacy "a disabled skill is absent from the group's
    tool list" — a run is now for exactly one skill, so absence from the
    tool list means the run cannot be built at all."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)

    await _make_skill(db, group.id, server.id, name="skill_enabled", enabled=True)
    skill_disabled = await _make_skill(
        db, group.id, server.id, name="skill_disabled", enabled=False
    )

    user = await _make_role_user(db)
    persona = await grant_via_persona(db, user_id=user.id, persona_id=group.id)

    resolve = AsyncMock()
    with patch("backend.agents.groups.base.resolve_model", resolve):
        with pytest.raises(NoSkillsConfiguredError):
            await PersonaSubagent(persona.id, skill_disabled.id).run(
                user_id=user.id,
                audit_event_id=uuid.uuid4(),
                sequence=1,
                message="test",
                db=db,
            )
    resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_mcp_server_blocks_skill_tool(db):
    """A skill's tool declared on a disabled MCP server is not registered;
    its tool on an enabled server is."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)

    server_enabled = await _make_mcp_server(db, display_name="server_enabled", enabled=True)
    server_disabled = await _make_mcp_server(db, display_name="server_disabled", enabled=False)

    skill = await _make_skill(db, group.id, server_enabled.id, name="two_servers")
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server_disabled.id, mcp_tool="other_tool"))
    await db.flush()

    user = await _make_role_user(db)
    persona = await grant_via_persona(db, user_id=user.id, skill_id=skill.id, persona_id=group.id)

    captured_tools: list = []

    async def _resolve_model(model_id, _db):
        return FunctionModel(_one_shot_tool_call_fn("two_servers__test_tool"))

    async def mock_mcp_result(*args, **kwargs):
        return "result"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.Agent", side_effect=_capturing_agent(captured_tools)),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mock_mcp_result),
    ):
        result = await PersonaSubagent(persona.id, skill.id).run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=1,
            message="test",
            db=db,
        )

    assert result.skill_name == "two_servers"
    assert result.mcp_server_name == "server_enabled"
    assert {t.name for t in captured_tools if t.name != "read_more"} == {"two_servers__test_tool"}


@pytest.mark.asyncio
async def test_single_call_turn_behaves_correctly(db):
    """A single-call turn (the pre- common case) still dispatches exactly once
    and populates SubagentRunResult correctly — the "existing behaviour unregressed"
    regression guard. The hard 5-call cap lives in test_multi_step_subagent.py.
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id)
    user = await _make_role_user(db)
    persona = await grant_via_persona(db, user_id=user.id, skill_id=skill.id, persona_id=group.id)

    subagent = PersonaSubagent(persona.id, skill.id)

    mcp_call_count = 0

    async def mock_mcp_call(*args, **kwargs):
        nonlocal mcp_call_count
        mcp_call_count += 1
        return "result"

    async def _resolve_model(model_id, _db):
        return FunctionModel(_one_shot_tool_call_fn(skill.name, {"foo": "bar"}))

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mock_mcp_call),
    ):
        audit_event_id = uuid.uuid4()
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=1,
            message="test",
            db=db,
        )

    assert mcp_call_count == 1
    assert result.skill_name == skill.name
    assert result.mcp_server_name == server.display_name
    assert result.mcp_tool == "test_tool"
    assert result.arguments == {"foo": "bar"}
    assert result.tool_result == "result"
    assert result.dispatch_via is None
    assert result.stopped_early is False
    assert len(result.calls) == 1
    assert result.calls[0].skill_name == skill.name


async def _attach_test_tool(db: AsyncSession, persona: Persona, server: McpServer) -> None:
    from backend.tests.fixtures.persona_access import attach_server

    server.capability_manifest = {"tools": [{"name": "test_tool", "inputSchema": {}}]}
    await db.flush()
    await attach_server(db, persona.id, server.id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("invoke_skill", [False, True])
async def test_canonical_trace_sequence_per_turn(db, invoke_skill):
    """A successful single-persona turn produces the expected trace sequence
    — with no routing call. A persona-direct call emits
    ``tool_selected``; an invoked skill's call ``skill_selected``."""
    provider = await _make_provider(db)
    supervisor_model = await _make_model(db, provider.id)
    subagent_model = await _make_model(db, provider.id)

    group = await _make_group(db, subagent_model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id)
    if not invoke_skill:
        await _attach_test_tool(db, group, server)
    user = await _make_role_user(db)
    await _set_supervisor_model(db, supervisor_model.id)
    _persona, conversation = await _connected_conversation(db, user, group)

    audit_event_id = uuid.uuid4()

    def _no_supervisor(model_id, _db):
        raise AssertionError("no Supervisor model call with one persona")

    async def _resolve_subagent_model(model_id, _db):
        return FunctionModel(_one_shot_tool_call_fn(skill.name if invoke_skill else "test_tool"))

    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_no_supervisor),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_subagent_model),
        patch("backend.agents.groups.base.mcp_client.call_tool") as mock_mcp,
        patch("backend.agents.supervisor.write_trace_event", side_effect=_make_trace_writer(db)),
        patch("backend.agents.groups.base.write_trace_event", side_effect=_make_trace_writer(db)),
    ):

        async def mock_mcp_result(*args, **kwargs):
            return "test result"

        mock_mcp.side_effect = mock_mcp_result

        await Supervisor().run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=1,
            message="test message",
            db=db,
            conversation_id=conversation.id,
            skill_id=skill.id if invoke_skill else None,
        )

        events = await _get_trace_events(db, audit_event_id)
        event_types = [e.event_type for e in events]

        expected_sequence = [
            TraceEventType.RBAC_CHECK.value,
            TraceEventType.GROUP_ROUTED.value,
            (TraceEventType.SKILL_SELECTED if invoke_skill else TraceEventType.TOOL_SELECTED).value,
            TraceEventType.RBAC_CHECK.value,
            TraceEventType.IDENTITY_PROXIED.value,
            TraceEventType.TOOL_CALLED.value,
            TraceEventType.TOOL_RESULT.value,
            TraceEventType.RESPONSE_SYNTHESIZED.value,
        ]

        assert event_types == expected_sequence


async def _two_personas(db: AsyncSession):
    provider = await _make_provider(db)
    supervisor_model = await _make_model(db, provider.id)
    group_a = await _make_group(db, supervisor_model.id, name="sales-ops")
    group_b = await _make_group(db, supervisor_model.id, name="finance")
    server = await _make_mcp_server(db)
    user = await _make_role_user(db)
    await _set_supervisor_model(db, supervisor_model.id)
    await connect(db, user.id, group_a.id)
    await connect(db, user.id, group_b.id)
    conversation = await conversation_selecting(db, user.id, group_a.id, group_b.id)
    return group_a, group_b, server, user, conversation


def _route_to(persona: Persona):
    from backend.agents.supervisor import _build_route_model

    return _build_route_model([str(persona.id)])(persona_id=str(persona.id))


@pytest.mark.asyncio
async def test_low_confidence_routing_emits_clarification(db):
    """Two personas, the routing model asks which: clarification_requested."""
    _a, _b, _server, user, conversation = await _two_personas(db)
    audit_event_id = uuid.uuid4()

    with (
        patch("backend.providers.registry.resolve_model") as mock_resolve,
        patch("backend.agents.supervisor.Agent") as mock_agent_class,
        patch("backend.agents.supervisor.write_trace_event", side_effect=_make_trace_writer(db)),
        patch("backend.agents.groups.base.write_trace_event", side_effect=_make_trace_writer(db)),
    ):
        mock_resolve.return_value = AsyncMock()

        mock_agent = AsyncMock()
        mock_agent_class.return_value = mock_agent

        from backend.agents.supervisor import _Clarify

        mock_agent.run.return_value = _mock_run_result(
            _Clarify(question="Could you clarify what you need?")
        )

        result = await Supervisor().run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=1,
            message="ambiguous request",
            db=db,
            conversation_id=conversation.id,
        )

        assert result.clarification_request == "Could you clarify what you need?"
        assert result.persona_id is None

        events = await _get_trace_events(db, audit_event_id)
        event_types = [e.event_type for e in events]

        assert TraceEventType.CLARIFICATION_REQUESTED in event_types
        assert TraceEventType.GROUP_ROUTED not in event_types


@pytest.mark.asyncio
async def test_supervisor_gate_denial_short_circuits(db):
    """The Supervisor's fresh gate — "the picked persona is still in the
    live selection" — denies before any subagent is built: here the picked
    persona is disabled while the routing call runs. The denial carries
    ``persona_name`` on the exception and writes RBAC_DENIED, with no
    GROUP_ROUTED, SKILL_SELECTED or TOOL_SELECTED."""
    _a, group_b, _server, user, conversation = await _two_personas(db)
    audit_event_id = uuid.uuid4()

    async def _route_then_disable(*args, **kwargs):
        group_b.enabled = False
        await db.flush()
        return _mock_run_result(_route_to(group_b))

    with (
        patch("backend.providers.registry.resolve_model") as mock_resolve,
        patch("backend.agents.supervisor.Agent") as mock_agent_class,
        patch("backend.agents.supervisor.PersonaSubagent") as mock_subagent_cls,
        patch("backend.agents.supervisor.write_trace_event", side_effect=_make_trace_writer(db)),
        patch("backend.agents.groups.base.write_trace_event", side_effect=_make_trace_writer(db)),
    ):
        mock_resolve.return_value = AsyncMock()

        mock_agent = AsyncMock()
        mock_agent_class.return_value = mock_agent
        mock_agent.run.side_effect = _route_then_disable

        with pytest.raises(SupervisorRBACDeniedError) as exc_info:
            await Supervisor().run(
                user_id=user.id,
                audit_event_id=audit_event_id,
                sequence=1,
                message="test message",
                db=db,
                conversation_id=conversation.id,
            )

        # The raise site carries the persona for the turn-level
        # audit row (admin-only channel, never streamed).
        assert exc_info.value.persona_name == group_b.name
        assert exc_info.value.skill_name is None
        mock_subagent_cls.assert_not_called()

        events = await _get_trace_events(db, audit_event_id)
        event_types = [e.event_type for e in events]

        assert TraceEventType.RBAC_DENIED in event_types
        assert TraceEventType.GROUP_ROUTED not in event_types
        assert TraceEventType.SKILL_SELECTED not in event_types
        assert TraceEventType.TOOL_SELECTED not in event_types


@pytest.mark.asyncio
async def test_supervisor_fresh_gate_does_not_read_the_security_profile(db):
    """A profile restricts servers and tools, never a persona. A profile
    denying the picked persona's attached tool, assigned while the routing
    call runs, does not refuse the persona at the Supervisor — the
    persona's run is built, and the profile applies per tool call inside it
    (``test_security_profile_gate.py``)."""
    from backend.tests.fixtures.security_profiles import assign_profile

    _a, group_b, server, user, conversation = await _two_personas(db)
    await _attach_test_tool(db, group_b, server)

    async def _route_then_assign_profile(*args, **kwargs):
        await assign_profile(
            db, user.id, name="Late profile", tools={(server.id, "test_tool"): "deny"}
        )
        return _mock_run_result(_route_to(group_b))

    skill = await _make_skill(db, group_b.id, server.id)
    with (
        patch("backend.providers.registry.resolve_model") as mock_resolve,
        patch("backend.agents.supervisor.Agent") as mock_agent_class,
        patch("backend.agents.supervisor.PersonaSubagent") as mock_subagent_cls,
        patch("backend.agents.supervisor.write_trace_event", side_effect=_make_trace_writer(db)),
    ):
        mock_resolve.return_value = AsyncMock()
        mock_agent = AsyncMock()
        mock_agent_class.return_value = mock_agent
        mock_agent.run.side_effect = _route_then_assign_profile
        mock_subagent_instance = AsyncMock()
        mock_subagent_instance.run.return_value = _stub_subagent_result(skill, server)
        mock_subagent_cls.return_value = mock_subagent_instance

        await Supervisor().run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=1,
            message="test message",
            db=db,
            conversation_id=conversation.id,
        )

    mock_subagent_cls.assert_called_once_with(group_b.id, None, None)


@pytest.mark.asyncio
async def test_skill_level_rbac_denial_never_leaks_skill_name_in_trace_stream(db):
    """A per-call access denial must not put the skill's name in ANY trace event.

    The persona offers the skill but the user is NOT connected to it —
    `PersonaSubagent.run` has no connection gate of its own at build time
    (that lives in Supervisor.run), so this isolates the per-call
    `check_skill_access` gate in `_check_dispatch_guards`.
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, name="secret-skill-name")
    user = await _make_role_user(db)
    persona = group
    await offer_skill(db, persona.id, skill.id)
    # Deliberately no connect() — the user reaches nothing.

    audit_event_id = uuid.uuid4()

    async def _resolve_subagent_model(model_id, _db):
        return FunctionModel(_one_shot_tool_call_fn(skill.name))

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_subagent_model),
        patch("backend.agents.groups.base.mcp_client.call_tool") as mock_mcp,
        patch("backend.agents.groups.base.write_trace_event", side_effect=_make_trace_writer(db)),
    ):
        mock_mcp.side_effect = AsyncMock(return_value="test result")

        subagent = PersonaSubagent(persona.id, skill.id)

        with pytest.raises(RBACDeniedError):
            await subagent.run(
                user_id=user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="please use the secret skill",
                db=db,
            )

        events = await _get_trace_events(db, audit_event_id)

        # No skill_selected event was written at all — the ordering fix.
        event_types = [e.event_type for e in events]
        assert TraceEventType.SKILL_SELECTED not in event_types
        assert TraceEventType.RBAC_DENIED in event_types

        # Belt-and-braces: the skill's name must not appear ANYWHERE in ANY
        # payload of ANY event written for this turn, under any key name —
        # this is what actually proves the invariant, independent of which
        # event type would have carried it.
        for event in events:
            payload = event.payload or {}
            assert skill.name not in json.dumps(payload), (
                f"skill name leaked in {event.event_type} payload: {payload}"
            )

        # The rbac_denied row carries persona_name (for the redacted
        # TracePanel row to say "Not authorised to use <persona>...") and
        # explicitly no skill_name.
        rbac_denied_events = [e for e in events if e.event_type == TraceEventType.RBAC_DENIED]
        assert len(rbac_denied_events) == 1
        assert rbac_denied_events[0].payload == {"persona_name": persona.name}
        mock_mcp.assert_not_called()


@pytest.mark.asyncio
async def test_skill_level_rbac_grant_still_emits_skill_selected_with_name(db):
    """Sanity check: the earlier fix does not silently drop skill_selected for a legitimate turn."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, name="granted-skill")
    user = await _make_role_user(db)
    persona = await grant_via_persona(db, user_id=user.id, skill_id=skill.id, persona_id=group.id)

    audit_event_id = uuid.uuid4()

    async def _resolve_subagent_model(model_id, _db):
        return FunctionModel(_one_shot_tool_call_fn(skill.name))

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_subagent_model),
        patch("backend.agents.groups.base.mcp_client.call_tool") as mock_mcp,
        patch("backend.agents.groups.base.write_trace_event", side_effect=_make_trace_writer(db)),
    ):
        mock_mcp.side_effect = AsyncMock(return_value="test result")

        await PersonaSubagent(persona.id, skill.id).run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="please use the granted skill",
            db=db,
        )

        events = await _get_trace_events(db, audit_event_id)
        skill_selected_events = [e for e in events if e.event_type == TraceEventType.SKILL_SELECTED]

        assert len(skill_selected_events) == 1
        assert skill_selected_events[0].payload == {"skill_name": skill.name}


@pytest.mark.asyncio
async def test_selection_without_a_connection_confers_no_access(db):
    """A conversation selecting a persona the user is NOT
    connected to has an empty live selection — PersonaSelectionRequiredError
    before routing, no subagent. (This once also seeded role grants to
    prove they were ignored; the roles tables are gone.)
    """
    provider = await _make_provider(db)
    supervisor_model = await _make_model(db, provider.id)
    group = await _make_group(db, supervisor_model.id)
    server = await _make_mcp_server(db)
    await _make_skill(db, group.id, server.id)
    user = await _make_role_user(db)
    await _set_supervisor_model(db, supervisor_model.id)

    persona = group
    conversation = await conversation_selecting(db, user.id, persona.id)

    with (
        patch("backend.agents.supervisor.Agent") as mock_agent_class,
        patch("backend.agents.supervisor.PersonaSubagent") as mock_subagent_cls,
    ):
        with pytest.raises(PersonaSelectionRequiredError):
            await Supervisor().run(
                user_id=user.id,
                audit_event_id=uuid.uuid4(),
                sequence=1,
                message="test message",
                db=db,
                conversation_id=conversation.id,
            )
        mock_agent_class.assert_not_called()
        mock_subagent_cls.assert_not_called()

    # Control: connecting the user (nothing else changes) makes the persona live.
    await connect(db, user.id, persona.id)
    assert [p.id for p in await _supervisor.live_selection(db, conversation.id, user.id)] == [
        persona.id
    ]


# ---------------------------------------------------------------------------
# Selection, as re-keyed: there is
# no automatic mode any more — an empty selection is an error — and the
# routing choice set is the selected personas' offers only. The rest of
# the selection behaviour (union order, drop-outs, first-offer-wins) is in
# test_persona_routing.py.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_persona_selection_raises_selection_required(db):
    """Inverted from the old rule ("an unselected conversation routes
    byte-identically to automatic"): a conversation with zero
    ``conversation_personas`` rows cannot route at all, even when the user
    is connected to personas offering skills — PersonaSelectionRequiredError
    before any routing model is built."""
    provider = await _make_provider(db)
    supervisor_model = await _make_model(db, provider.id)
    group = await _make_group(db, supervisor_model.id)
    server = await _make_mcp_server(db)
    await _make_skill(db, group.id, server.id)
    user = await _make_role_user(db)
    await _set_supervisor_model(db, supervisor_model.id)
    await grant_via_persona(db, user_id=user.id, persona_id=group.id)
    conversation = await conversation_selecting(db, user.id)  # zero selected

    with patch("backend.agents.supervisor.Agent") as mock_agent_class:
        with pytest.raises(PersonaSelectionRequiredError):
            await Supervisor().run(
                user_id=user.id,
                audit_event_id=uuid.uuid4(),
                sequence=1,
                message="test message",
                db=db,
                conversation_id=conversation.id,
            )
        mock_agent_class.assert_not_called()


@pytest.mark.asyncio
async def test_unselected_connected_persona_never_in_routing_choice_set(db):
    """Selecting A and C scopes routing to A and C: a persona B the user is
    ALSO connected to is not selected, so it is not in what
    ``_build_route_model`` is asked to build the enum from."""
    provider = await _make_provider(db)
    supervisor_model = await _make_model(db, provider.id)
    group_a = await _make_group(db, supervisor_model.id, name="sales-ops")
    group_b = await _make_group(db, supervisor_model.id, name="finance")
    group_c = await _make_group(db, supervisor_model.id, name="legal")
    user = await _make_role_user(db)
    await _set_supervisor_model(db, supervisor_model.id)
    for g in (group_a, group_b, group_c):
        await connect(db, user.id, g.id)
    conversation = await conversation_selecting(db, user.id, group_a.id, group_c.id)

    with (
        patch("backend.providers.registry.resolve_model") as mock_resolve,
        patch("backend.agents.supervisor.Agent") as mock_agent_class,
        patch("backend.agents.supervisor._build_route_model") as mock_build_route_model,
    ):
        mock_resolve.return_value = AsyncMock()
        mock_agent = AsyncMock()
        mock_agent_class.return_value = mock_agent
        from backend.agents.supervisor import _Clarify

        mock_agent.run.return_value = _mock_run_result(_Clarify(question="which one?"))

        await Supervisor().run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=1,
            message="test message",
            db=db,
            conversation_id=conversation.id,
        )

    mock_build_route_model.assert_called_once_with([str(group_a.id), str(group_c.id)])


@pytest.mark.asyncio
async def test_a_profile_never_removes_a_persona_from_the_routing_choice_set(db):
    """A profile denying every tool a selected persona attaches narrows its
    calls, never the Supervisor's choice set."""
    from backend.tests.fixtures.security_profiles import assign_profile

    group_a, group_b, server, user, conversation = await _two_personas(db)
    await _attach_test_tool(db, group_a, server)
    await assign_profile(db, user.id, tools={(server.id, "test_tool"): "deny"})

    with (
        patch("backend.providers.registry.resolve_model") as mock_resolve,
        patch("backend.agents.supervisor.Agent") as mock_agent_class,
        patch("backend.agents.supervisor._build_route_model") as mock_build_route_model,
    ):
        mock_resolve.return_value = AsyncMock()
        mock_agent = AsyncMock()
        mock_agent_class.return_value = mock_agent
        from backend.agents.supervisor import _Clarify

        mock_agent.run.return_value = _mock_run_result(_Clarify(question="which one?"))

        await Supervisor().run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=1,
            message="test message",
            db=db,
            conversation_id=conversation.id,
        )

    mock_build_route_model.assert_called_once_with([str(group_a.id), str(group_b.id)])


@pytest.mark.asyncio
async def test_disabled_persona_never_offered_as_routing_candidate(db):
    """Chat parity for the `enabled`-axis automation gate: drives
    the REAL ``Supervisor.run`` with the ONLY selected persona disabled
    (``personas.enabled``). ``backend.agents.supervisor.Agent`` is
    patched only as a not-called PROBE — the disabled persona drops out of
    the live selection, leaving nothing to route to, so the turn raises
    PersonaSelectionRequiredError before any routing model is constructed
    and before any RBAC/routing trace is written.

    Rewritten from the legacy "no skill groups are currently available"
    early return: an empty live selection is now an error the chat layer
    surfaces, not a canned response.

    This is the chat-side twin of
    test_ai_step_dispatch.py::test_library_skill_step_denied_when_persona_disabled."""
    provider = await _make_provider(db)
    supervisor_model = await _make_model(db, provider.id)
    group = await _make_group(db, supervisor_model.id)
    server = await _make_mcp_server(db)
    await _make_skill(db, group.id, server.id, name="skill-in-disabled-group")
    user = await _make_role_user(db)
    await _set_supervisor_model(db, supervisor_model.id)
    # Connected and selected — only the `enabled` flag can exclude it.
    _persona, conversation = await _connected_conversation(db, user, group)
    group.enabled = False
    await db.flush()

    audit_event_id = uuid.uuid4()

    with (
        patch("backend.agents.supervisor.Agent") as mock_agent_class,
        patch("backend.agents.supervisor.write_trace_event", side_effect=_make_trace_writer(db)),
    ):
        with pytest.raises(PersonaSelectionRequiredError):
            await Supervisor().run(
                user_id=user.id,
                audit_event_id=audit_event_id,
                sequence=1,
                message="test message",
                db=db,
                conversation_id=conversation.id,
            )
        mock_agent_class.assert_not_called()

    assert await _get_trace_events(db, audit_event_id) == []

    # Control: re-enabling the persona puts it back in the live selection.
    group.enabled = True
    await db.flush()
    assert [p.id for p in await _supervisor.live_selection(db, conversation.id, user.id)] == [
        group.id
    ]
