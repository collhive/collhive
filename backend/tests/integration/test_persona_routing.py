"""Integration tests for the persona dispatch (this
supersedes the earlier per-turn skill routing).

Drives the REAL ``Supervisor.run`` and, unless a test says otherwise, the
real ``PersonaSubagent`` tool loop against the real test database. Only the
true external seams are mocked: ``resolve_model`` (every LLM is a
pydantic-ai ``FunctionModel``), the routing call itself where a test needs a
side effect between routing and dispatch, and the MCP transport
(``backend.agents.groups.base.mcp_client.call_tool``).

What is pinned here:
  1. one selected persona — NO Supervisor model call at all; the run
     registers exactly the persona's attached tools (NULL through the
     manifest, a list intersected), minus profile-denied ones, minus what
     the user's own per-user tool view cannot see; the answer is the
     persona's own final text, relayed as a ``text_chunk``;
  2. two or more — the Supervisor's only outputs are ``route(persona_id)``
     (a closed enum over the live selection, described by
     ``personas.description``) and ``clarify``;
  3. an invoked skill — no Supervisor call even with two personas; the run
     registers the persona's tools ∪ the skill's, the skill's instructions
     are appended, its model override wins; a skill no live persona offers
     raises ``SkillNotInvocableError``;
  4. model resolution — persona model + persona backup;
  5. live selection drop-out; none left -> ``PersonaSelectionRequiredError``;
  6. the fresh gate between routing and dispatch;
  7. the routed / rbac_check trace payloads;
  8. consult targets are the conversation's other live-selected personas;
     the nested run is that persona's own run; one handoff per turn.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.exceptions import RBACDeniedError
from backend.agents.llm import _text_chunk_cb
from backend.agents.supervisor import (
    PersonaSelectionRequiredError,
    SkillNotInvocableError,
    Supervisor,
    _build_route_model,
)
from backend.constants import CONSULT_PERSONA_TOOL_NAME, DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.credentials import UserMcpToolView
from backend.db.models.governance import AgentTraceEvent
from backend.db.models.identity import User
from backend.db.models.personas import Persona, UserPersona
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.db.models.security_profiles import SecurityProfile, SecurityProfileTool
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.model_lists import set_skill_models, set_system_models
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    conversation_selecting,
    make_persona,
    offer_skill,
)
from backend.tests.fixtures.prompt_capture import prompt_of
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_mcp_static_credentials import (
    _make_static_server,
    _store_user_credential,
)

# These tests script "an attempt, its one retry, then the
# backup" — test doubles run with one retry (`one_retry_test_doubles`).
pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")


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


# ---------------------------------------------------------------------------
# Builders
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
        provider_id=provider_id,
        model_identifier=f"test-model-{uuid.uuid4()}",
        display_name="Test Model",
    )
    db.add(model)
    await db.flush()
    return model


async def _set_supervisor_model(db: AsyncSession, model_id: uuid.UUID) -> None:
    config = await db.get(SystemConfig, 1)
    if config is None:
        db.add(SystemConfig(id=1, platform_version="0.0.0"))
    await db.flush()
    # The Supervisor's list is just its model unless a test
    # adds backups after it; no guard model.
    await set_system_models(db, "supervisor", model_id)
    await set_system_models(db, "guard")


def _manifest(*names: str) -> dict:
    return {
        "tools": [
            {"name": n, "description": f"{n} tool", "inputSchema": {"type": "object"}}
            for n in names
        ]
    }


async def _make_server(db: AsyncSession, *tools: str) -> McpServer:
    server = McpServer(
        display_name=f"Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
        capability_manifest=_manifest(*(tools or ("test_tool",))),
    )
    db.add(server)
    await db.flush()
    return server


async def _make_persona(
    db: AsyncSession,
    model_id: uuid.UUID | None,
    name: str,
    *,
    backup_model_id: uuid.UUID | None = None,
    description: str | None = None,
) -> Persona:
    return await make_persona(
        db,
        model_id=model_id,
        name=name,
        backup_model_id=backup_model_id,
        description=description,
        icon_url=f"https://icons.example/{name}.png",
    )


async def _make_skill(
    db: AsyncSession,
    persona: Persona | None,
    server: McpServer,
    name: str,
    *,
    tool: str = "test_tool",
    enabled: bool = True,
    subagent_model_id: uuid.UUID | None = None,
    instructions: str = "",
) -> Skill:
    """A library skill declaring *tool* on *server*, offered by *persona*."""
    skill = Skill(name=name, display_name=name, enabled=enabled, instructions=instructions)
    db.add(skill)
    await db.flush()
    if subagent_model_id is not None:
        await set_skill_models(db, skill.id, subagent_model_id)
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool=tool))
    await db.flush()
    if persona is not None:
        await offer_skill(db, persona.id, skill.id)
    return skill


async def _make_user(db: AsyncSession) -> User:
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


async def _disconnect(db: AsyncSession, user_id: uuid.UUID, persona_id: uuid.UUID) -> None:
    await db.execute(
        delete(UserPersona).where(
            UserPersona.user_id == user_id, UserPersona.persona_id == persona_id
        )
    )
    await db.flush()


async def _deny_tool(db: AsyncSession, user: User, server_id: uuid.UUID, tool: str) -> None:
    profile = SecurityProfile(name=f"profile-{uuid.uuid4().hex[:8]}")
    db.add(profile)
    await db.flush()
    db.add(
        SecurityProfileTool(
            profile_id=profile.id, mcp_server_id=server_id, mcp_tool=tool, effect="deny"
        )
    )
    user.security_profile_id = profile.id
    await db.flush()


async def _trace_events(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AgentTraceEvent]:
    await drain_pending_writes()
    result = await db.execute(
        select(AgentTraceEvent)
        .where(AgentTraceEvent.audit_event_id == audit_event_id)
        .order_by(AgentTraceEvent.sequence)
    )
    return list(result.scalars().all())


async def _mcp_ok(*args: Any, **kwargs: Any) -> str:
    return "tool result"


def _one_shot(tool_name: str | None, answer: str = "done"):
    """Tool-loop model fn: call *tool_name* once (when given), then answer."""
    n = [0]

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n[0] += 1
        if n[0] == 1 and tool_name is not None:
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args={})])
        return ModelResponse(parts=[TextPart(content=answer)])

    return fn


def _forbidden_supervisor(model_id, _db):
    raise AssertionError("the Supervisor's model was resolved on a path that must not call it")


class _RoutingCapture:
    """The Supervisor's own FunctionModel: records what the routing call was
    offered (the route tool's ``persona_id`` enum, the output tool names and
    the system prompt), then routes to ``target`` or clarifies."""

    def __init__(self, target: uuid.UUID | None) -> None:
        self.target = target
        self.enum: list[str] | None = None
        self.output_tools: list[str] | None = None
        self.system_prompt: str = ""
        self.calls = 0

    def model(self) -> FunctionModel:
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.calls += 1
            self.output_tools = sorted(t.name for t in info.output_tools)
            route = [t for t in info.output_tools if t.name == "route"]
            prop = route[0].parameters_json_schema["properties"]["persona_id"]
            # A one-value Literal renders as `const`, not `enum`.
            self.enum = list(prop["enum"]) if "enum" in prop else [prop["const"]]
            self.system_prompt = prompt_of(messages)
            if self.target is None:
                return ModelResponse(
                    parts=[ToolCallPart(tool_name="clarify", args={"question": "Which one?"})]
                )
            return ModelResponse(
                parts=[ToolCallPart(tool_name="route", args={"persona_id": str(self.target)})]
            )

        return FunctionModel(fn)


class _World:
    provider: LlmProvider
    supervisor_model: LlmModel
    model: LlmModel
    server: McpServer
    user: User


async def _world(db: AsyncSession) -> _World:
    w = _World()
    w.provider = await _make_provider(db)
    w.supervisor_model = await _make_model(db, w.provider.id)
    await _set_supervisor_model(db, w.supervisor_model.id)
    w.model = await _make_model(db, w.provider.id)
    w.server = await _make_server(db, "t_alpha", "t_beta", "t_gamma")
    w.user = await _make_user(db)
    return w


def _capturing_agent(sink: list[list[str]], prompts: list[str] | None = None):
    """Stand-in for ``backend.agents.groups.base.Agent`` recording each
    run's registered tool names (and system prompt), then building the real
    Agent."""

    def _factory(model_arg: Any, *, tools: Any = (), **kwargs: Any) -> Agent:
        # `read_more` is registered with every loop but offered to
        # the model only once a result was cut: not what these tests pin.
        sink.append(sorted(t.name for t in tools if t.name != "read_more"))
        if prompts is not None:
            prompts.append(kwargs.get("instructions") or "")
        return Agent(model_arg, tools=tools, **kwargs)

    return _factory


async def _run(db, w: _World, conversation_id, *, message: str = "go", **kwargs):
    return await Supervisor().run(
        user_id=w.user.id,
        audit_event_id=kwargs.pop("audit_event_id", uuid.uuid4()),
        sequence=1,
        message=message,
        db=db,
        conversation_id=conversation_id,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 1. One selected persona — no Supervisor call; the persona's attached tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_persona_makes_no_supervisor_call_and_runs_its_attached_tools(db):
    """One selected persona: the Supervisor's model is never resolved (a
    resolve raises), the run registers exactly the persona's attached tools
    — server A attached with NULL (every manifest tool, a profile-denied one
    left out), server B with a list (intersected with its manifest: the
    drifted name is not offered) — and the answer is the persona's own
    final text, relayed once as a text chunk."""
    w = await _world(db)
    other = await _make_server(db, "b_one", "b_two")
    persona = await _make_persona(db, w.model.id, f"solo-{uuid.uuid4().hex[:8]}")
    await attach_server(db, persona.id, w.server.id, None)
    await attach_server(db, persona.id, other.id, ["b_one", "b_gone"])
    # A skill it offers is NOT registered on a plain turn (skills are invoked).
    await _make_skill(db, persona, w.server, "offered-skill", tool="t_alpha")
    await connect(db, w.user.id, persona.id)
    await _deny_tool(db, w.user, w.server.id, "t_gamma")
    conversation = await conversation_selecting(db, w.user.id, persona.id)

    tool_sets: list[list[str]] = []
    prompts: list[str] = []
    chunks: list[str] = []

    async def _chunk(text_: str) -> None:
        chunks.append(text_)

    async def _subagent_resolve(model_id, _db):
        return FunctionModel(_one_shot("t_beta", answer="persona answer"))

    audit_event_id = uuid.uuid4()
    token = _text_chunk_cb.set(_chunk)
    try:
        with (
            patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
            patch("backend.agents.groups.base.resolve_model", side_effect=_subagent_resolve),
            patch(
                "backend.agents.groups.base.Agent", side_effect=_capturing_agent(tool_sets, prompts)
            ),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
        ):
            result = await _run(db, w, conversation.id, audit_event_id=audit_event_id)
    finally:
        _text_chunk_cb.reset(token)

    assert tool_sets == [["b_one", "t_alpha", "t_beta"]]
    assert result.response == "persona answer"
    assert chunks == ["persona answer"]
    assert result.persona_id == persona.id
    assert result.skill_name is None  # a persona-direct call has no skill
    assert result.mcp_tool == "t_beta"
    # The persona's own rules — a tool when the request needs one.
    assert "When the request needs no tool" in prompts[0]

    events = await _trace_events(db, audit_event_id)
    routed = [e for e in events if e.event_type == TraceEventType.GROUP_ROUTED.value]
    assert routed[0].payload["reason"] == "single_persona"
    assert "skill_id" not in routed[0].payload
    types = [e.event_type for e in events]
    assert TraceEventType.SKILL_SELECTED.value not in types
    selected = [e for e in events if e.event_type == TraceEventType.TOOL_SELECTED.value]
    assert [e.payload for e in selected] == [
        {"persona_name": persona.name, "mcp_server": w.server.display_name, "mcp_tool": "t_beta"}
    ]
    called = [e for e in events if e.event_type == TraceEventType.TOOL_CALLED.value]
    assert selected[0].sequence < called[0].sequence


@pytest.mark.asyncio
async def test_single_persona_with_no_supervisor_model_configured_still_answers(db):
    """The single-persona path does not need a Supervisor model at all."""
    w = await _world(db)
    await set_system_models(db, "supervisor")
    await db.flush()
    persona = await _make_persona(db, w.model.id, f"nosup-{uuid.uuid4().hex[:8]}")
    await connect(db, w.user.id, persona.id)
    conversation = await conversation_selecting(db, w.user.id, persona.id)

    async def _subagent_resolve(model_id, _db):
        return FunctionModel(_one_shot(None, answer="tool-less answer"))

    with patch("backend.agents.groups.base.resolve_model", side_effect=_subagent_resolve):
        result = await _run(db, w, conversation.id)
    assert result.response == "tool-less answer"


@pytest.mark.asyncio
async def test_per_user_view_narrows_a_null_attachment(db):
    """A per-user static server attached with ``tool_names`` NULL expands
    through the SHARED manifest; the user's own tool view removes
    what their credential cannot see — the attached set is the ceiling."""
    w = await _world(db)
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=None)
    server.capability_manifest = _manifest("pu_read", "pu_write")
    await db.flush()
    await _store_user_credential(db, w.user.id, server.id, "user-secret")
    db.add(
        UserMcpToolView(
            user_id=w.user.id,
            mcp_server_id=server.id,
            tool_names=["pu_read"],
            checked_at=datetime.now(UTC),
        )
    )
    await db.flush()
    persona = await _make_persona(db, w.model.id, f"pu-{uuid.uuid4().hex[:8]}")
    await attach_server(db, persona.id, server.id, None)
    await connect(db, w.user.id, persona.id)
    conversation = await conversation_selecting(db, w.user.id, persona.id)

    tool_sets: list[list[str]] = []

    async def _subagent_resolve(model_id, _db):
        return FunctionModel(_one_shot(None))

    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
        patch("backend.agents.groups.base.resolve_model", side_effect=_subagent_resolve),
        patch("backend.agents.groups.base.Agent", side_effect=_capturing_agent(tool_sets)),
    ):
        await _run(db, w, conversation.id)

    assert tool_sets == [["pu_read"]]


@pytest.mark.asyncio
async def test_persona_with_no_attachment_runs_tool_less(db):
    """A persona attaching nothing answers in one tools-free call."""
    w = await _world(db)
    persona = await _make_persona(db, w.model.id, f"bare-{uuid.uuid4().hex[:8]}")
    await connect(db, w.user.id, persona.id)
    conversation = await conversation_selecting(db, w.user.id, persona.id)
    tool_sets: list[list[str]] = []

    async def _subagent_resolve(model_id, _db):
        return FunctionModel(_one_shot(None, answer="hello"))

    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
        patch("backend.agents.groups.base.resolve_model", side_effect=_subagent_resolve),
        patch("backend.agents.groups.base.Agent", side_effect=_capturing_agent(tool_sets)),
    ):
        result = await _run(db, w, conversation.id)
    assert tool_sets == [[]]
    assert result.response == "hello"


# ---------------------------------------------------------------------------
# 2. Two or more — the Supervisor picks a persona or asks which
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_personas_route_over_a_persona_enum_in_selection_order(db):
    w = await _world(db)
    # Created first, selected SECOND.
    second = await _make_persona(
        db, w.model.id, f"second-{uuid.uuid4().hex[:8]}", description="Money questions"
    )
    first = await _make_persona(db, w.model.id, f"first-{uuid.uuid4().hex[:8]}")
    await attach_server(db, second.id, w.server.id, ["t_beta"])
    await connect(db, w.user.id, first.id)
    await connect(db, w.user.id, second.id)
    conversation = await conversation_selecting(db, w.user.id, first.id, second.id)

    routing = _RoutingCapture(target=second.id)
    tool_sets: list[list[str]] = []

    async def _supervisor_resolve(model_id, _db):
        assert model_id == w.supervisor_model.id
        return routing.model()

    async def _subagent_resolve(model_id, _db):
        return FunctionModel(_one_shot("t_beta", answer="second answered"))

    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_supervisor_resolve),
        patch("backend.agents.groups.base.resolve_model", side_effect=_subagent_resolve),
        patch("backend.agents.groups.base.Agent", side_effect=_capturing_agent(tool_sets)),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        result = await _run(db, w, conversation.id, audit_event_id=audit_event_id)

    assert routing.calls == 1
    assert routing.enum == [str(first.id), str(second.id)]
    # The only outputs: pick a persona, or ask which — no direct answer.
    assert routing.output_tools == ["clarify", "route"]
    assert f"- {first.id} ({first.name}): {first.name}" in routing.system_prompt
    assert f"- {second.id} ({second.name}): Money questions" in routing.system_prompt
    assert result.persona_id == second.id
    assert result.response == "second answered"
    # The picked persona's run, with the other one consultable.
    assert tool_sets == [sorted(["t_beta", CONSULT_PERSONA_TOOL_NAME])]
    events = await _trace_events(db, audit_event_id)
    routed = [e for e in events if e.event_type == TraceEventType.GROUP_ROUTED.value]
    assert routed[0].payload["reason"] == "routed"


@pytest.mark.asyncio
async def test_two_personas_clarify_returns_the_question_and_runs_nothing(db):
    w = await _world(db)
    pa = await _make_persona(db, w.model.id, f"pa-{uuid.uuid4().hex[:8]}")
    pb = await _make_persona(db, w.model.id, f"pb-{uuid.uuid4().hex[:8]}")
    await connect(db, w.user.id, pa.id)
    await connect(db, w.user.id, pb.id)
    conversation = await conversation_selecting(db, w.user.id, pa.id, pb.id)
    routing = _RoutingCapture(target=None)
    subagent_cls = MagicMock()

    async def _supervisor_resolve(model_id, _db):
        return routing.model()

    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_supervisor_resolve),
        patch("backend.agents.supervisor.PersonaSubagent", subagent_cls),
    ):
        result = await _run(db, w, conversation.id)

    assert result.clarification_request == "Which one?"
    assert result.response == "Which one?"
    subagent_cls.assert_not_called()


@pytest.mark.asyncio
async def test_two_personas_without_a_supervisor_model_raise(db):
    w = await _world(db)
    await set_system_models(db, "supervisor")
    await db.flush()
    pa = await _make_persona(db, w.model.id, f"pa-{uuid.uuid4().hex[:8]}")
    pb = await _make_persona(db, w.model.id, f"pb-{uuid.uuid4().hex[:8]}")
    await connect(db, w.user.id, pa.id)
    await connect(db, w.user.id, pb.id)
    conversation = await conversation_selecting(db, w.user.id, pa.id, pb.id)
    with pytest.raises(ValueError, match="Supervisor model is not configured"):
        await _run(db, w, conversation.id)


# ---------------------------------------------------------------------------
# 3. An invoked skill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invoked_skill_unions_tools_appends_instructions_uses_override(db):
    """Two personas selected, the second offers the skill: no Supervisor
    call; the run is under the offering persona with its attached tool AND
    the skill's own declared tool (named after the skill), the skill's
    instructions in the system prompt, the skill's model override."""
    w = await _world(db)
    skill_server = await _make_server(db, "s_tool")
    override = await _make_model(db, w.provider.id)
    pa = await _make_persona(db, w.model.id, f"pa-{uuid.uuid4().hex[:8]}")
    pb = await _make_persona(db, w.model.id, f"pb-{uuid.uuid4().hex[:8]}")
    await attach_server(db, pb.id, w.server.id, ["t_alpha"])
    skill = await _make_skill(
        db,
        pb,
        skill_server,
        "invoice-check",
        tool="s_tool",
        subagent_model_id=override.id,
        instructions="Check every invoice line.",
    )
    await connect(db, w.user.id, pa.id)
    await connect(db, w.user.id, pb.id)
    conversation = await conversation_selecting(db, w.user.id, pa.id, pb.id)

    tool_sets: list[list[str]] = []
    prompts: list[str] = []
    resolved: list[uuid.UUID] = []

    async def _subagent_resolve(model_id, _db):
        resolved.append(model_id)
        return FunctionModel(_one_shot("invoice-check", answer="checked"))

    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
        patch("backend.agents.groups.base.resolve_model", side_effect=_subagent_resolve),
        patch("backend.agents.groups.base.Agent", side_effect=_capturing_agent(tool_sets, prompts)),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        result = await _run(
            db, w, conversation.id, audit_event_id=audit_event_id, skill_id=skill.id
        )

    assert result.persona_id == pb.id
    assert result.response == "checked"
    assert result.skill_name == "invoice-check"
    assert resolved == [override.id]
    assert tool_sets == [sorted(["invoice-check", "t_alpha", CONSULT_PERSONA_TOOL_NAME])]
    assert "Check every invoice line." in prompts[0]
    events = await _trace_events(db, audit_event_id)
    routed = [e for e in events if e.event_type == TraceEventType.GROUP_ROUTED.value]
    assert routed[0].payload["reason"] == "skill_invoked"
    assert routed[0].payload["skill_id"] == str(skill.id)
    assert [e.payload for e in events if e.event_type == TraceEventType.SKILL_SELECTED.value] == [
        {"skill_name": "invoice-check"}
    ]


@pytest.mark.asyncio
async def test_invoked_skill_lasts_one_turn(db):
    """The next turn without ``skill_id`` is the persona's own run again."""
    w = await _world(db)
    persona = await _make_persona(db, w.model.id, f"p-{uuid.uuid4().hex[:8]}")
    skill = await _make_skill(db, persona, w.server, "once-skill", tool="t_alpha")
    await connect(db, w.user.id, persona.id)
    conversation = await conversation_selecting(db, w.user.id, persona.id)
    tool_sets: list[list[str]] = []

    async def _subagent_resolve(model_id, _db):
        return FunctionModel(_one_shot(None))

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_subagent_resolve),
        patch("backend.agents.groups.base.Agent", side_effect=_capturing_agent(tool_sets)),
    ):
        await _run(db, w, conversation.id, skill_id=skill.id)
        await _run(db, w, conversation.id)
    assert tool_sets == [["once-skill"], []]


@pytest.mark.asyncio
async def test_invoked_skill_no_live_persona_offers_raises_skill_not_invocable(db):
    w = await _world(db)
    selected = await _make_persona(db, w.model.id, f"sel-{uuid.uuid4().hex[:8]}")
    unselected = await _make_persona(db, w.model.id, f"uns-{uuid.uuid4().hex[:8]}")
    elsewhere = await _make_skill(db, unselected, w.server, "elsewhere-skill")
    disabled = await _make_skill(db, selected, w.server, "disabled-skill", enabled=False)
    await connect(db, w.user.id, selected.id)
    await connect(db, w.user.id, unselected.id)
    conversation = await conversation_selecting(db, w.user.id, selected.id)
    subagent_cls = MagicMock()
    with patch("backend.agents.supervisor.PersonaSubagent", subagent_cls):
        for skill_id in (elsewhere.id, disabled.id, uuid.uuid4()):
            with pytest.raises(SkillNotInvocableError):
                await _run(db, w, conversation.id, skill_id=skill_id)
    subagent_cls.assert_not_called()


# ---------------------------------------------------------------------------
# 4. Model resolution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_uses_persona_model_and_persona_backup(db):
    w = await _world(db)
    backup_model = await _make_model(db, w.provider.id)
    persona = await _make_persona(
        db, w.model.id, f"p-{uuid.uuid4().hex[:8]}", backup_model_id=backup_model.id
    )
    await attach_server(db, persona.id, w.server.id, ["t_alpha"])
    await connect(db, w.user.id, persona.id)
    conversation = await conversation_selecting(db, w.user.id, persona.id)

    resolved: list[uuid.UUID] = []
    by_id: dict[uuid.UUID, FunctionModel] = {}
    loop_calls: list[dict[str, Any]] = []

    async def _subagent_resolve(model_id, _db):
        resolved.append(model_id)
        by_id.setdefault(model_id, FunctionModel(_one_shot("t_alpha")))
        return by_id[model_id]

    from backend.agents.llm import run_agent_with_retry_fallback as real_loop

    async def _spy_loop(agent, message, **kwargs):
        loop_calls.append({"model": agent.model, "backups": kwargs.get("backups")})
        return await real_loop(agent, message, **kwargs)

    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
        patch("backend.agents.groups.base.resolve_model", side_effect=_subagent_resolve),
        patch("backend.agents.groups.base.run_agent_with_retry_fallback", side_effect=_spy_loop),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        await _run(db, w, conversation.id)

    assert resolved == [w.model.id, backup_model.id]
    assert loop_calls[0]["model"] is by_id[w.model.id]
    assert [b.model for b in loop_calls[0]["backups"]] == [by_id[backup_model.id]]


@pytest.mark.asyncio
async def test_routing_falls_back_to_the_supervisors_migrated_backup(db):
    """Behaviour unchanged: the Supervisor's
    earlier single backup is now a one-entry ``supervisor`` backup list —
    the routing call still retries the failing primary, then routes on that
    backup, and the turn answers."""
    w = await _world(db)
    backup = await _make_model(db, w.provider.id)
    await set_system_models(db, "supervisor", w.supervisor_model.id, backup.id)
    pa, pb, conversation = await _two_selected(db, w)
    routing = _RoutingCapture(target=pb.id)
    primary_calls = 0

    def _failing(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal primary_calls
        primary_calls += 1
        raise ModelHTTPError(status_code=503, model_name="primary", body="")

    async def _supervisor_resolve(model_id, _db):
        if model_id == w.supervisor_model.id:
            return FunctionModel(_failing)
        assert model_id == backup.id
        return routing.model()

    async def _subagent_resolve(model_id, _db):
        return FunctionModel(_one_shot(None, answer="pb answered"))

    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_supervisor_resolve),
        patch("backend.agents.groups.base.resolve_model", side_effect=_subagent_resolve),
        patch("backend.agents.llm.random.uniform", return_value=0.0),
    ):
        result = await _run(db, w, conversation.id, audit_event_id=audit_event_id)

    assert primary_calls == 2  # the primary and its one retry
    assert routing.calls == 1
    assert result.persona_id == pb.id
    assert result.response == "pb answered"
    events = await _trace_events(db, audit_event_id)
    fallbacks = [e for e in events if e.event_type == TraceEventType.LLM_FALLBACK.value]
    assert len(fallbacks) == 1


# ---------------------------------------------------------------------------
# 5. Live selection
# ---------------------------------------------------------------------------


async def _two_selected(db: AsyncSession, w: _World):
    pa = await _make_persona(db, w.model.id, f"pa-{uuid.uuid4().hex[:8]}")
    pb = await _make_persona(db, w.model.id, f"pb-{uuid.uuid4().hex[:8]}")
    await connect(db, w.user.id, pa.id)
    await connect(db, w.user.id, pb.id)
    conversation = await conversation_selecting(db, w.user.id, pa.id, pb.id)
    return pa, pb, conversation


async def _route_only(db: AsyncSession, w: _World, conversation_id) -> _RoutingCapture:
    """Run a turn whose routing clarifies — only the routing call's offered
    enum matters."""
    routing = _RoutingCapture(target=None)

    async def _supervisor_resolve(model_id, _db):
        return routing.model()

    with patch("backend.agents.supervisor.resolve_model", side_effect=_supervisor_resolve):
        await _run(db, w, conversation_id, message="hi")
    return routing


async def _personal_skill_world(db, w: _World, *, tool: str = "t_alpha"):
    """A home persona attaching ``t_alpha`` and the user's PERSONAL skill
    taught on it; the user is connected to the persona."""
    from backend.tests.fixtures.persona_access import make_personal_skill

    home = await _make_persona(db, w.model.id, f"home-{uuid.uuid4().hex[:8]}")
    await attach_server(db, home.id, w.server.id, [tool])
    await connect(db, w.user.id, home.id)
    skill = await make_personal_skill(
        db, w.user.id, home.id, name="my-skill", display_name="My skill"
    )
    return home, skill


@pytest.mark.asyncio
async def test_owner_invokes_a_personal_skill_when_its_home_persona_is_selected(db):
    """The `/` picker's `skill_id` of a personal skill runs under
    its home persona (no Supervisor call, even with other personas selected)
    — the persona's attached tools are registered alongside."""
    w = await _world(db)
    home, skill = await _personal_skill_world(db, w)
    other = await _make_persona(db, w.model.id, f"other-{uuid.uuid4().hex[:8]}")
    await connect(db, w.user.id, other.id)
    conversation = await conversation_selecting(db, w.user.id, other.id, home.id)
    tool_sets: list[list[str]] = []

    async def _subagent_resolve(model_id, _db):
        return FunctionModel(_one_shot(None, answer="mine"))

    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
        patch("backend.agents.groups.base.resolve_model", side_effect=_subagent_resolve),
        patch("backend.agents.groups.base.Agent", side_effect=_capturing_agent(tool_sets)),
    ):
        result = await _run(
            db, w, conversation.id, audit_event_id=audit_event_id, skill_id=skill.id
        )

    assert result.persona_id == home.id
    assert result.response == "mine"
    assert tool_sets == [sorted(["t_alpha", CONSULT_PERSONA_TOOL_NAME])]
    events = await _trace_events(db, audit_event_id)
    routed = [e for e in events if e.event_type == TraceEventType.GROUP_ROUTED.value]
    assert routed[0].payload["reason"] == "skill_invoked"


@pytest.mark.asyncio
async def test_a_personal_skill_is_not_invocable_unless_its_home_persona_is_selected(db):
    """`skill_not_invocable` when the home persona is not in the
    conversation's selection — even though the owner is connected to it."""
    w = await _world(db)
    home, skill = await _personal_skill_world(db, w)
    other = await _make_persona(db, w.model.id, f"other-{uuid.uuid4().hex[:8]}")
    await connect(db, w.user.id, other.id)
    conversation = await conversation_selecting(db, w.user.id, other.id)
    subagent_cls = MagicMock()
    with patch("backend.agents.supervisor.PersonaSubagent", subagent_cls):
        with pytest.raises(SkillNotInvocableError):
            await _run(db, w, conversation.id, skill_id=skill.id)
    subagent_cls.assert_not_called()


@pytest.mark.asyncio
async def test_a_personal_skill_is_not_invocable_by_another_user_on_the_same_persona(db):
    """A colleague connected to the same home persona, selecting it,
    invoking the owner's `skill_id` — and an admin — get `skill_not_invocable`."""
    w = await _world(db)
    home, skill = await _personal_skill_world(db, w)
    for stranger_role in ("user", "admin"):
        stranger = await _make_user(db)
        stranger.role = stranger_role
        await connect(db, stranger.id, home.id)
        conversation = await conversation_selecting(db, stranger.id, home.id)
        subagent_cls = MagicMock()
        with patch("backend.agents.supervisor.PersonaSubagent", subagent_cls):
            with pytest.raises(SkillNotInvocableError):
                await Supervisor().run(
                    user_id=stranger.id,
                    audit_event_id=uuid.uuid4(),
                    sequence=1,
                    message="go",
                    db=db,
                    conversation_id=conversation.id,
                    skill_id=skill.id,
                )
        subagent_cls.assert_not_called()


@pytest.mark.asyncio
async def test_a_personal_skill_goes_dormant_with_its_persona_and_returns(db):
    """Disconnect: the persona drops out of the live selection, so the turn
    cannot run at all (PersonaSelectionRequiredError) and the skill is not
    invocable; disabled likewise; reconnect/re-enable restore it unchanged."""
    w = await _world(db)
    home, skill = await _personal_skill_world(db, w)
    keep = await _make_persona(db, w.model.id, f"keep-{uuid.uuid4().hex[:8]}")
    await connect(db, w.user.id, keep.id)
    conversation = await conversation_selecting(db, w.user.id, keep.id, home.id)

    async def _subagent_resolve(model_id, _db):
        return FunctionModel(_one_shot(None, answer="mine"))

    async def _invoke():
        with (
            patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
            patch("backend.agents.groups.base.resolve_model", side_effect=_subagent_resolve),
        ):
            return await _run(db, w, conversation.id, skill_id=skill.id)

    assert (await _invoke()).persona_id == home.id

    await _disconnect(db, w.user.id, home.id)
    with pytest.raises(SkillNotInvocableError):
        await _invoke()
    await connect(db, w.user.id, home.id)
    assert (await _invoke()).persona_id == home.id

    home.enabled = False
    await db.flush()
    with pytest.raises(SkillNotInvocableError):
        await _invoke()
    home.enabled = True
    await db.flush()
    assert (await _invoke()).persona_id == home.id


@pytest.mark.asyncio
async def test_subagent_refuses_a_personal_skill_run_for_a_stranger(db):
    """``PersonaSubagent._load`` is the registration-time backstop — the
    owner's personal skill is never built for another user."""
    from backend.agents.groups.base import NoSkillsConfiguredError, PersonaSubagent

    w = await _world(db)
    home, skill = await _personal_skill_world(db, w)
    stranger = await _make_user(db)
    await connect(db, stranger.id, home.id)
    with pytest.raises(NoSkillsConfiguredError):
        await PersonaSubagent(home.id, skill.id).run(
            user_id=stranger.id,
            audit_event_id=uuid.uuid4(),
            sequence=1,
            message="hi",
            db=db,
        )


@pytest.mark.asyncio
async def test_disabled_selected_persona_drops_out(db):
    w = await _world(db)
    pa, pb, conversation = await _two_selected(db, w)
    assert (await _route_only(db, w, conversation.id)).enum == [str(pa.id), str(pb.id)]

    pa.enabled = False
    await db.flush()

    # One persona left: no routing call at all.
    async def _subagent_resolve(model_id, _db):
        return FunctionModel(_one_shot(None))

    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
        patch("backend.agents.groups.base.resolve_model", side_effect=_subagent_resolve),
    ):
        result = await _run(db, w, conversation.id)
    assert result.persona_id == pb.id

    pa.enabled = True
    await db.flush()
    assert (await _route_only(db, w, conversation.id)).enum == [str(pa.id), str(pb.id)]


@pytest.mark.asyncio
async def test_no_live_selected_persona_raises_selection_required(db):
    """One selected persona disabled, the other disconnected: nothing is
    left — PersonaSelectionRequiredError, before any model call."""
    w = await _world(db)
    pa, pb, conversation = await _two_selected(db, w)
    pa.enabled = False
    await _disconnect(db, w.user.id, pb.id)

    with patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor):
        with pytest.raises(PersonaSelectionRequiredError):
            await _run(db, w, conversation.id, message="hi")


# ---------------------------------------------------------------------------
# 6. The fresh gate between routing and dispatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fresh_gate_denies_when_disconnected_during_routing(db):
    """The selection is read BEFORE the routing call; the gate re-reads it
    AFTER. Disconnecting the user from the picked persona while routing runs
    ends the turn with RBACDeniedError and an RBAC_DENIED trace (actor
    supervisor) — and no PersonaSubagent run."""
    w = await _world(db)
    pa, pb, conversation = await _two_selected(db, w)

    async def _supervisor_resolve(model_id, _db):
        return FunctionModel(lambda m, i: ModelResponse(parts=[TextPart(content="unused")]))

    async def _route_and_disconnect(agent, message, **kwargs):
        await _disconnect(db, w.user.id, pb.id)
        route = _build_route_model([str(pa.id), str(pb.id)])
        return SimpleNamespace(output=route(persona_id=str(pb.id)))

    subagent_cls = MagicMock()
    subagent_cls.return_value.run = AsyncMock(
        side_effect=AssertionError("the fresh gate let a PersonaSubagent run")
    )
    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_supervisor_resolve),
        patch(
            "backend.agents.supervisor.run_agent_with_retry_fallback",
            side_effect=_route_and_disconnect,
        ),
        patch("backend.agents.supervisor.PersonaSubagent", subagent_cls),
    ):
        with pytest.raises(RBACDeniedError) as exc_info:
            await _run(db, w, conversation.id, audit_event_id=audit_event_id)

    assert exc_info.value.persona_name == pb.name
    subagent_cls.assert_not_called()
    events = await _trace_events(db, audit_event_id)
    denied = [e for e in events if e.event_type == TraceEventType.RBAC_DENIED.value]
    assert len(denied) == 1
    assert denied[0].actor == "supervisor"
    assert denied[0].payload == {"persona_name": pb.name}
    types = [e.event_type for e in events]
    assert TraceEventType.GROUP_ROUTED.value not in types


# ---------------------------------------------------------------------------
# 7. Trace fields
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_routed_and_rbac_check_trace_payloads(db):
    w = await _world(db)
    persona = await _make_persona(db, w.model.id, f"trace-{uuid.uuid4().hex[:8]}")
    await connect(db, w.user.id, persona.id)
    conversation = await conversation_selecting(db, w.user.id, persona.id)

    async def _subagent_resolve(model_id, _db):
        return FunctionModel(_one_shot(None))

    audit_event_id = uuid.uuid4()
    with patch("backend.agents.groups.base.resolve_model", side_effect=_subagent_resolve):
        await _run(db, w, conversation.id, audit_event_id=audit_event_id)

    events = await _trace_events(db, audit_event_id)
    routed = [e for e in events if e.event_type == TraceEventType.GROUP_ROUTED.value]
    assert len(routed) == 1
    assert routed[0].actor == "supervisor"
    assert routed[0].payload == {
        "persona_id": str(persona.id),
        "persona_name": persona.name,
        "persona_icon_url": persona.icon_url,
        "reason": "single_persona",
    }
    assert persona.icon_url
    supervisor_checks = [
        e
        for e in events
        if e.event_type == TraceEventType.RBAC_CHECK.value and e.actor == "supervisor"
    ]
    assert len(supervisor_checks) == 1
    assert supervisor_checks[0].payload == {"persona_name": persona.name, "granted": True}
    assert supervisor_checks[0].sequence < routed[0].sequence
    synthesized = [e for e in events if e.event_type == TraceEventType.RESPONSE_SYNTHESIZED.value]
    assert [e.payload["source"] for e in synthesized] == ["persona_answer"]


# ---------------------------------------------------------------------------
# 8. Consult — the conversation's other live personas
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consult_targets_are_the_other_live_personas_one_handoff_never_nested(db):
    """A and B are selected, C is connected but not selected. Routing picks
    A; consult targets are exactly B (never A itself, never C). A consults
    twice: the first runs B's own run (B's attached tools, no consult tool),
    the second is refused by the one-handoff budget."""
    w = await _world(db)
    model_b = await _make_model(db, w.provider.id)
    pa = await _make_persona(db, w.model.id, f"ca-{uuid.uuid4().hex[:8]}")
    pb = await _make_persona(db, model_b.id, f"cb-{uuid.uuid4().hex[:8]}", description="Money")
    pc = await _make_persona(db, model_b.id, f"cc-{uuid.uuid4().hex[:8]}")
    await attach_server(db, pa.id, w.server.id, ["t_alpha"])
    await attach_server(db, pb.id, w.server.id, ["t_beta"])
    for p in (pa, pb, pc):
        await connect(db, w.user.id, p.id)
    conversation = await conversation_selecting(db, w.user.id, pa.id, pb.id)

    routing = _RoutingCapture(target=pa.id)
    outer_n = [0]

    def outer_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        outer_n[0] += 1
        if outer_n[0] in (1, 2):
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=CONSULT_PERSONA_TOOL_NAME,
                        args={"persona": str(pb.id), "question": f"q{outer_n[0]}"},
                    )
                ]
            )
        return ModelResponse(parts=[TextPart(content="outer done")])

    def nested_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="finance says hi")])

    async def _supervisor_resolve(model_id, _db):
        return routing.model()

    async def _subagent_resolve(model_id, _db):
        if model_id == w.model.id:
            return FunctionModel(outer_fn)
        return FunctionModel(nested_fn)

    tool_sets: list[list[str]] = []
    consult_schemas: list[dict] = []
    consult_descriptions: list[str] = []

    def _factory(model_arg: Any, *, tools: Any = (), **kwargs: Any) -> Agent:
        tool_sets.append(sorted(t.name for t in tools if t.name != "read_more"))
        for t in tools:
            if t.name == CONSULT_PERSONA_TOOL_NAME:
                consult_schemas.append(t.function_schema.json_schema)
                consult_descriptions.append(t.description or "")
        return Agent(model_arg, tools=tools, **kwargs)

    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_supervisor_resolve),
        patch("backend.agents.groups.base.resolve_model", side_effect=_subagent_resolve),
        patch("backend.agents.groups.base.Agent", side_effect=_factory),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        result = await _run(
            db, w, conversation.id, message="ask finance", audit_event_id=audit_event_id
        )

    assert result.response == "outer done"
    assert len(consult_schemas) == 1
    assert consult_schemas[0]["properties"]["persona"]["enum"] == [str(pb.id)]
    assert f"- {pb.id} ({pb.name}): Money" in consult_descriptions[0]
    assert str(pc.id) not in consult_descriptions[0]
    # Two agents: the outer (A's tool + consult) and ONE nested (B's own
    # tool — no consult tool; the second consult never ran).
    assert tool_sets == [sorted(["t_alpha", CONSULT_PERSONA_TOOL_NAME]), ["t_beta"]]

    events = await _trace_events(db, audit_event_id)
    consulted = [e for e in events if e.event_type == TraceEventType.PERSONA_CONSULTED.value]
    assert [e.payload["status"] for e in consulted] == ["started", "success", "limit"]
    assert consulted[0].payload["target_persona_id"] == str(pb.id)
    assert consulted[0].payload["target_skill_id"] is None


# ---------------------------------------------------------------------------
# 9. The persona's answer streams as it is written
# ---------------------------------------------------------------------------

_LONG_ANSWER = (
    "The Meridian account renewed on the first of March for three years, with "
    "a ten percent uplift on the platform fee and the support tier unchanged; "
    "the owner is Dana and the next review is in September."
)


def _streamed(tool_name: str | None, answer: str, *, preamble: str | None = None):
    """A ``stream_function``: on the first request, optionally a text
    *preamble* and then a call to *tool_name*; afterwards *answer* in
    eight-character deltas."""
    n = [0]

    async def sfn(messages: list[ModelMessage], info: AgentInfo):
        n[0] += 1
        if n[0] == 1 and tool_name is not None:
            if preamble:
                yield preamble
            yield {0: DeltaToolCall(name=tool_name, json_args="{}")}
            return
        for i in range(0, len(answer), 8):
            yield answer[i : i + 8]

    return sfn


async def _run_collecting_chunks(db, w, conversation_id, resolve, **kwargs):
    chunks: list[str] = []

    async def _chunk(text_: str) -> None:
        chunks.append(text_)

    token = _text_chunk_cb.set(_chunk)
    try:
        with (
            patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
            patch("backend.agents.groups.base.resolve_model", side_effect=resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
        ):
            result = await _run(db, w, conversation_id, **kwargs)
    finally:
        _text_chunk_cb.reset(token)
    return result, chunks


@pytest.mark.asyncio
async def test_persona_answer_streams_in_chunks_and_a_tool_round_does_not(db):
    """The tool loop's final answer reaches the chunk callback in several
    chunks whose concatenation is the stored answer; the tool round's short
    preamble ("Let me look.") is never streamed."""
    w = await _world(db)
    persona = await _make_persona(db, w.model.id, f"st-{uuid.uuid4().hex[:8]}")
    await attach_server(db, persona.id, w.server.id, ["t_alpha"])
    await connect(db, w.user.id, persona.id)
    conversation = await conversation_selecting(db, w.user.id, persona.id)

    async def _resolve(model_id, _db):
        return FunctionModel(
            stream_function=_streamed("t_alpha", _LONG_ANSWER, preamble="Let me look.")
        )

    result, chunks = await _run_collecting_chunks(db, w, conversation.id, _resolve)

    assert result.response == _LONG_ANSWER
    assert result.mcp_tool == "t_alpha"
    assert len(chunks) >= 2
    assert "".join(chunks) == _LONG_ANSWER
    assert not any("Let me look." in c for c in chunks)


@pytest.mark.asyncio
async def test_tool_less_persona_answer_streams_in_chunks(db):
    """A persona attaching nothing answers in one tools-free call — streamed
    too."""
    w = await _world(db)
    persona = await _make_persona(db, w.model.id, f"sl-{uuid.uuid4().hex[:8]}")
    await connect(db, w.user.id, persona.id)
    conversation = await conversation_selecting(db, w.user.id, persona.id)

    async def _resolve(model_id, _db):
        return FunctionModel(stream_function=_streamed(None, _LONG_ANSWER))

    result, chunks = await _run_collecting_chunks(db, w, conversation.id, _resolve)

    assert result.response == _LONG_ANSWER
    assert len(chunks) >= 2
    assert "".join(chunks) == _LONG_ANSWER


@pytest.mark.asyncio
async def test_invoked_skill_answer_streams_in_chunks(db):
    """An invoked skill's run streams its final answer the same way."""
    w = await _world(db)
    persona = await _make_persona(db, w.model.id, f"ss-{uuid.uuid4().hex[:8]}")
    skill = await _make_skill(db, persona, w.server, "stream-skill", tool="t_alpha")
    await connect(db, w.user.id, persona.id)
    conversation = await conversation_selecting(db, w.user.id, persona.id)

    async def _resolve(model_id, _db):
        return FunctionModel(stream_function=_streamed("stream-skill", _LONG_ANSWER))

    result, chunks = await _run_collecting_chunks(
        db, w, conversation.id, _resolve, skill_id=skill.id
    )

    assert result.response == _LONG_ANSWER
    assert result.skill_name == "stream-skill"
    assert len(chunks) >= 2
    assert "".join(chunks) == _LONG_ANSWER


@pytest.mark.asyncio
async def test_short_answer_is_sent_once_whole(db):
    """An answer shorter than the hold-back arrives as one chunk at the end
    of its response — still exactly the stored answer, never twice."""
    w = await _world(db)
    persona = await _make_persona(db, w.model.id, f"sh-{uuid.uuid4().hex[:8]}")
    await connect(db, w.user.id, persona.id)
    conversation = await conversation_selecting(db, w.user.id, persona.id)

    async def _resolve(model_id, _db):
        return FunctionModel(stream_function=_streamed(None, "Short answer."))

    result, chunks = await _run_collecting_chunks(db, w, conversation.id, _resolve)

    assert result.response == "Short answer."
    assert chunks == ["Short answer."]


@pytest.mark.asyncio
async def test_consulted_personas_text_is_never_streamed(db):
    """A's run consults B; B's model streams its answer, but only A's final
    answer reaches the chunk callback (I6)."""
    w = await _world(db)
    model_b = await _make_model(db, w.provider.id)
    pa = await _make_persona(db, w.model.id, f"sa-{uuid.uuid4().hex[:8]}")
    pb = await _make_persona(db, model_b.id, f"sb-{uuid.uuid4().hex[:8]}")
    await attach_server(db, pa.id, w.server.id, ["t_alpha"])
    for p in (pa, pb):
        await connect(db, w.user.id, p.id)
    conversation = await conversation_selecting(db, w.user.id, pa.id, pb.id)
    nested_text = "finance says the invoice was paid in full on the fifth " * 4

    outer_n = [0]

    async def outer_stream(messages: list[ModelMessage], info: AgentInfo):
        outer_n[0] += 1
        if outer_n[0] == 1:
            yield {
                0: DeltaToolCall(
                    name=CONSULT_PERSONA_TOOL_NAME,
                    json_args=f'{{"persona": "{pb.id}", "question": "paid?"}}',
                )
            }
            return
        for i in range(0, len(_LONG_ANSWER), 8):
            yield _LONG_ANSWER[i : i + 8]

    async def nested_stream(messages: list[ModelMessage], info: AgentInfo):
        for i in range(0, len(nested_text), 8):
            yield nested_text[i : i + 8]

    routing = _RoutingCapture(target=pa.id)

    async def _supervisor_resolve(model_id, _db):
        return routing.model()

    async def _resolve(model_id, _db):
        if model_id == w.model.id:
            return FunctionModel(stream_function=outer_stream)
        return FunctionModel(stream_function=nested_stream)

    chunks: list[str] = []

    async def _chunk(text_: str) -> None:
        chunks.append(text_)

    token = _text_chunk_cb.set(_chunk)
    try:
        with (
            patch("backend.agents.supervisor.resolve_model", side_effect=_supervisor_resolve),
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
        ):
            result = await _run(db, w, conversation.id)
    finally:
        _text_chunk_cb.reset(token)

    assert result.response == _LONG_ANSWER
    assert "".join(chunks) == _LONG_ANSWER
    assert not any("finance says" in c for c in chunks)


@pytest.mark.asyncio
async def test_a_long_preamble_before_a_tool_call_keeps_retry_and_backup(db):
    """Decision 2026-10-04: retry and backup stay available until
    the FINAL answer has started streaming. A 240-character preamble before
    a tool call streams past the hold-back, yet a 503 on the next request is
    still retried once, then moved to the persona's backup, which answers."""
    w = await _world(db)
    backup_model = await _make_model(db, w.provider.id)
    persona = await _make_persona(
        db, w.model.id, f"sp-{uuid.uuid4().hex[:8]}", backup_model_id=backup_model.id
    )
    await attach_server(db, persona.id, w.server.id, ["t_alpha"])
    await connect(db, w.user.id, persona.id)
    conversation = await conversation_selecting(db, w.user.id, persona.id)

    preamble = "Let me look that up for you. " * 8 + "x" * 8  # 240 characters
    assert len(preamble) == 240
    counts = {"primary": 0, "backup": 0}

    async def primary_stream(messages: list[ModelMessage], info: AgentInfo):
        counts["primary"] += 1
        if counts["primary"] == 1:
            yield preamble
            yield {0: DeltaToolCall(name="t_alpha", json_args="{}")}
            return
        raise ModelHTTPError(status_code=503, model_name="primary", body="")

    backup_stream = _streamed("t_alpha", _LONG_ANSWER)

    async def counted_backup(messages: list[ModelMessage], info: AgentInfo):
        if not any(isinstance(m, ModelResponse) for m in messages):
            counts["backup"] += 1
        async for item in backup_stream(messages, info):
            yield item

    models = {
        w.model.id: FunctionModel(stream_function=primary_stream),
        backup_model.id: FunctionModel(stream_function=counted_backup),
    }

    async def _resolve(model_id, _db):
        return models[model_id]

    with patch("backend.agents.llm.random.uniform", return_value=0.0):
        result, chunks = await _run_collecting_chunks(db, w, conversation.id, _resolve)

    assert counts == {"primary": 3, "backup": 1}
    assert result.response == _LONG_ANSWER
    # The preamble did reach the client (past the hold-back); the answer's
    # chunks follow, and the `response` frame replaces both.
    assert "".join(chunks) == preamble + _LONG_ANSWER


@pytest.mark.asyncio
async def test_a_model_error_after_the_final_answer_started_is_regenerated_once_not_retried(
    db,
):
    """Once the final answer's chunks have reached the client, a 503 is not
    retried in place (the primary is called once). The
    answer is then regenerated ONCE on the backup, after a `stream_reset`
    that discards the chunks already sent — previously the error
    propagated and the partial answer stayed (this test asserted that)."""
    from backend.agents.llm import _stream_reset_cb

    w = await _world(db)
    backup_model = await _make_model(db, w.provider.id)
    persona = await _make_persona(
        db, w.model.id, f"sf-{uuid.uuid4().hex[:8]}", backup_model_id=backup_model.id
    )
    await connect(db, w.user.id, persona.id)
    conversation = await conversation_selecting(db, w.user.id, persona.id)

    counts = {"primary": 0, "backup": 0}

    async def primary_stream(messages: list[ModelMessage], info: AgentInfo):
        counts["primary"] += 1
        for i in range(0, 200, 8):
            yield _LONG_ANSWER[i : i + 8]
        raise ModelHTTPError(status_code=503, model_name="primary", body="")

    async def backup_stream(messages: list[ModelMessage], info: AgentInfo):
        counts["backup"] += 1
        yield "regenerated"

    models = {
        w.model.id: FunctionModel(stream_function=primary_stream),
        backup_model.id: FunctionModel(stream_function=backup_stream),
    }

    async def _resolve(model_id, _db):
        return models[model_id]

    resets: list[tuple[str, str]] = []

    async def _reset(reason: str, model: str) -> None:
        resets.append((reason, model))

    token = _stream_reset_cb.set(_reset)
    try:
        with patch("backend.agents.llm.random.uniform", return_value=0.0):
            result, chunks = await _run_collecting_chunks(db, w, conversation.id, _resolve)
    finally:
        _stream_reset_cb.reset(token)

    assert counts == {"primary": 1, "backup": 1}
    assert resets == [("model_error", "backup")]
    assert result.response == "regenerated"
    assert chunks[-1] == "regenerated"


# ---------------------------------------------------------------------------
# 10. A pure-instruction skill under a persona that attaches tools: the persona's
# rules, and still "declares no tools"
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invoked_tool_less_skill_under_a_tool_attaching_persona(db):
    """The skill declares no tools; the persona attaches `t_alpha`. The run
    keeps the persona's tool (persona ∪ skill), uses the persona's rules —
    tools MAY be used, never "you must use at least one tool" — carries the
    skill's instructions, and reports ``declares_no_tools`` so an
    automation-style consumer never marks the answer ungrounded."""
    from backend.agents.groups.base import PersonaSubagent

    w = await _world(db)
    persona = await _make_persona(db, w.model.id, f"pi-{uuid.uuid4().hex[:8]}")
    await attach_server(db, persona.id, w.server.id, ["t_alpha"])
    skill = Skill(
        name=f"pure-{uuid.uuid4().hex[:8]}",
        display_name="Pure",
        enabled=True,
        instructions="Draft a polite reply.",
    )
    db.add(skill)
    await db.flush()
    await offer_skill(db, persona.id, skill.id)
    await connect(db, w.user.id, persona.id)

    tool_sets: list[list[str]] = []
    prompts: list[str] = []

    async def _resolve(model_id, _db):
        return FunctionModel(_one_shot(None, answer="a drafted reply"))

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.Agent", side_effect=_capturing_agent(tool_sets, prompts)),
    ):
        result = await PersonaSubagent(persona.id, skill.id).run(
            user_id=w.user.id,
            audit_event_id=uuid.uuid4(),
            sequence=1,
            message="reply to Dana",
            db=db,
        )

    assert tool_sets == [["t_alpha"]]
    assert "you must use at least one tool" not in prompts[0]
    assert "When the request needs no tool" in prompts[0]
    assert "Draft a polite reply." in prompts[0]
    assert result.direct_answer == "a drafted reply"
    assert result.declares_no_tools is True


# ---------------------------------------------------------------------------
# 11. Two raw tool names on ONE server that sanitize alike
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_tools_sanitizing_alike_on_one_server_both_register_and_dispatch(db):
    """`get.user` and `get_user` on one server, attached whole: both are
    registered under distinct names (a hash of the raw name tells them
    apart) and each dispatches to its own raw MCP name."""
    from backend.agents.groups.base import PersonaSubagent

    w = await _world(db)
    server = await _make_server(db, "get.user", "get_user")
    persona = await _make_persona(db, w.model.id, f"cl-{uuid.uuid4().hex[:8]}")
    await attach_server(db, persona.id, server.id, None)
    await connect(db, w.user.id, persona.id)

    offered: list[list[str]] = []
    n = [0]

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n[0] += 1
        names = sorted(t.name for t in info.function_tools)
        if n[0] == 1:
            offered.append(names)
            return ModelResponse(parts=[ToolCallPart(tool_name=name, args={}) for name in names])
        return ModelResponse(parts=[TextPart(content="both done")])

    dispatched: list[str] = []

    async def _mcp(base_url, server_name, mcp_tool, *args, **kwargs):
        dispatched.append(mcp_tool)
        return "ok"

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp),
    ):
        result = await PersonaSubagent(persona.id, None).run(
            user_id=w.user.id,
            audit_event_id=uuid.uuid4(),
            sequence=1,
            message="look both up",
            db=db,
        )

    assert len(offered[0]) == 2
    assert len(set(offered[0])) == 2
    assert all(name.startswith("get_user__") for name in offered[0])
    assert sorted(dispatched) == ["get.user", "get_user"]
    assert result.final_text == "both done"


@pytest.mark.asyncio
async def test_invoked_tool_less_skill_whose_persona_tools_are_all_denied(db):
    """Same skill, but the profile denies the persona's only tool: the run is
    tool-less, still ``declares_no_tools`` (the SKILL declares none), and is
    not told "the tools this task normally uses are unavailable"."""
    from backend.agents.groups.base import PersonaSubagent

    w = await _world(db)
    persona = await _make_persona(db, w.model.id, f"pd-{uuid.uuid4().hex[:8]}")
    await attach_server(db, persona.id, w.server.id, ["t_alpha"])
    skill = Skill(name=f"pure-{uuid.uuid4().hex[:8]}", display_name="Pure", enabled=True)
    db.add(skill)
    await db.flush()
    await offer_skill(db, persona.id, skill.id)
    await connect(db, w.user.id, persona.id)
    await _deny_tool(db, w.user, w.server.id, "t_alpha")

    prompts: list[str] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompts.append(prompt_of(messages))
        return ModelResponse(parts=[TextPart(content="drafted")])

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        result = await PersonaSubagent(persona.id, skill.id).run(
            user_id=w.user.id,
            audit_event_id=uuid.uuid4(),
            sequence=1,
            message="draft it",
            db=db,
        )

    assert result.direct_answer == "drafted"
    assert result.declares_no_tools is True
    assert "normally uses are unavailable" not in prompts[0]
