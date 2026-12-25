"""Integration tests for consult_persona — the handoff (re-keyed onto personas).

Drives the REAL ``PersonaSubagent.run``/``Supervisor.run`` tool loop with
pydantic-ai ``FunctionModel``s, mocking only true external seams
(``resolve_model``, the MCP tool call) — mirrors
``test_multi_step_subagent.py``'s discipline (that file's docstring is the
canonical statement of why: mocking ``Agent`` away would skip the real
tool-execution machinery, including the access/dispatch wrapper this feature
runs through).

A consult TARGET is a persona — the conversation's other
live-selected personas (``ConsultTarget``), picked by id in the tool's
``persona`` enum; the nested run is that persona's OWN run
(``PersonaSubagent(target, None)`` — its attached tools); access is "the
invoking user is connected to the persona and may use it", re-read fresh at
consult time, and every nested tool call is checked by ``check_tool_access``.

Maps onto the "Handoff invariants" (I1-I7):
  - I1/I3 — ``test_consult_nested_call_rechecked_under_invoking_user``
  - I4 (shared budget)   — ``test_consult_shared_tool_call_budget_exhausted_trips_limit``
  - I4 (one handoff only) — ``test_consult_second_attempt_in_one_turn_refused``
  - I6 + trace ordering  — ``test_consult_success_relays_in_own_voice_and_traces``
  - denied consult / ``test_consult_denied_not_connected_and_skill_names_never_leak``
  - disabled target      — ``test_consult_disabled_target_persona_refused``
  - nesting refused      — ``test_consult_nesting_refused_no_consult_tool_for_nested_run``
  - targets (enum)       — ``test_consult_enum_lists_the_other_live_personas_only``
  - automations (I7 scope) — ``test_ai_step_dispatch_never_registers_consult_tool``

Also covered here:
  - OAuth pass-through, + CredentialRequired —
    ``test_consult_nested_oauth_consent_required_propagates_out_of_outer_run``,
    ``test_consult_nested_oauth_transient_error_propagates_out_of_outer_run``,
    ``test_consult_nested_credential_required_propagates_out_of_outer_run``
  - fatal-tuple pins —
    ``test_consult_nested_autonomy_ceiling_error_propagates_out_of_outer_run``,
    ``test_consult_nested_undeclared_tool_error_propagates_out_of_outer_run``
  - zero targets -> no tool —
    ``test_consult_zero_targets_registers_no_consult_tool``
"""

import asyncio
import json
import logging
import os
import uuid
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.automation_ctx import ceiling_context
from backend.agents.exceptions import RBACDeniedError
from backend.agents.groups.base import (
    AutonomyCeilingError,
    ConsultTarget,
    PersonaSubagent,
    ReservedToolNameError,
    UndeclaredToolError,
)
from backend.agents.supervisor import Supervisor
from backend.automations.ai_step_dispatch import run_library_skill_step
from backend.constants import (
    CONSULT_PERSONA_GENERIC_ERROR,
    CONSULT_PERSONA_TOOL_NAME,
    DEFAULT_PGCRYPTO_KEY,
    MAX_HANDOFFS_PER_TURN,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStepStatus,
    TraceEventType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.db.models.identity import User
from backend.db.models.personas import Persona, UserPersona
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.identity.tokens import OAuthTransientError
from backend.oauth.consent import OAuthConsentRequired
from backend.services.mcp_credentials import CredentialRequired
from backend.tests.fixtures.caplog_records import own_records
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    conversation_selecting,
    offer_skill,
    set_persona_models,
)
from backend.tests.fixtures.prompt_capture import prompt_of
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
    """Let fire-and-forget audit/trace writer tasks complete before asserting on them."""
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


# ---------------------------------------------------------------------------
# Fixture builders (locally defined, mirrors test_multi_step_subagent.py's
# own convention of per-file helpers rather than importing another test
# module's private functions)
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
    await set_system_models(db, "supervisor", model_id)


async def _make_mcp_server(
    db: AsyncSession, *, capability_manifest: dict | None = None, enabled: bool = True
) -> McpServer:
    server = McpServer(
        display_name=f"Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=enabled,
        auth_type="none",
        capability_manifest=capability_manifest,
    )
    db.add(server)
    await db.flush()
    return server


def _manifest_with_required(tool_name: str, param: str) -> dict:
    """A native-MCP capability_manifest declaring *param* as REQUIRED on
    *tool_name* (mirrors ``test_multi_step_subagent.py``'s own helper of the
    same name — deliberately a local copy, per this file's own convention
    of per-file helpers, not a cross-file import of another test module's
    private function)."""
    return {
        "tools": [
            {
                "name": tool_name,
                "description": "A tool with a required parameter",
                "inputSchema": {
                    "type": "object",
                    "properties": {param: {"type": "string", "description": "required param"}},
                    "required": [param],
                },
            }
        ]
    }


async def _make_skill(
    db: AsyncSession,
    persona: Persona,
    server_id: uuid.UUID,
    name: str,
    *,
    mcp_tool: str = "test_tool",
    mutating: bool | None = None,
) -> Skill:
    """A library skill offered by *persona*."""
    skill = Skill(
        name=name,
        display_name=name,
        enabled=True,
    )
    db.add(skill)
    await db.flush()
    db.add(
        SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool=mcp_tool, mutating=mutating)
    )
    await db.flush()
    await offer_skill(db, persona.id, skill.id)
    return skill


async def _make_persona(
    db: AsyncSession,
    name: str,
    model_id: uuid.UUID,
    *,
    enabled: bool = True,
    description: str | None = None,
    prompt: str = "",
) -> Persona:
    persona = Persona(
        name=name,
        enabled=enabled,
        description=description,
        prompt=prompt,
    )
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, model_id)
    return persona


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


async def _disconnect(db: AsyncSession, user_id: uuid.UUID, persona_id: uuid.UUID) -> None:
    await db.execute(
        delete(UserPersona).where(
            UserPersona.user_id == user_id, UserPersona.persona_id == persona_id
        )
    )
    await db.flush()


async def _steps_for(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AuditToolCallStep]:
    result = await db.execute(
        select(AuditToolCallStep)
        .where(AuditToolCallStep.audit_tool_call_id == audit_event_id)
        .order_by(AuditToolCallStep.position)
    )
    return list(result.scalars().all())


async def _trace_events(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AgentTraceEvent]:
    result = await db.execute(
        select(AgentTraceEvent)
        .where(AgentTraceEvent.audit_event_id == audit_event_id)
        .order_by(AgentTraceEvent.sequence)
    )
    return list(result.scalars().all())


def _one_shot_tool_call_fn(tool_name: str, args: dict | None = None):
    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=args or {})])
        return ModelResponse(parts=[TextPart(content="done")])

    return model_fn


async def _mcp_ok(*args, **kwargs) -> str:
    return "tool result"


def _consult(persona: str, question: str) -> ModelResponse:
    return ModelResponse(
        parts=[
            ToolCallPart(
                tool_name=CONSULT_PERSONA_TOOL_NAME,
                args={"persona": persona, "question": question},
            )
        ]
    )


def _manifest(*names: str) -> dict:
    return {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in names]}


# ---------------------------------------------------------------------------
# Two-persona world: persona_a ("Sales Ops", offers sales-skill — the outer
# run) + persona_b ("Finance", attaches `finance_tool` — the consult target,
# whose own run is a persona run).
# ---------------------------------------------------------------------------


class _World:
    def __init__(self):
        self.provider = None
        self.server = None
        self.model_a = None
        self.model_b = None
        self.persona_a = None
        self.persona_b = None
        self.skill_a = None
        self.finance_server = None
        self.user = None

    def outer(self) -> PersonaSubagent:
        return PersonaSubagent(self.persona_a.id, self.skill_a.id)


async def _build_world(
    db: AsyncSession,
    *,
    connect_target: bool = True,
    target_persona_enabled: bool = True,
) -> _World:
    w = _World()
    w.provider = await _make_provider(db)
    w.model_a = await _make_model(db, w.provider.id)
    w.model_b = await _make_model(db, w.provider.id)
    w.server = await _make_mcp_server(db)

    w.persona_a = await _make_persona(db, "Sales Ops", w.model_a.id)
    w.persona_b = await _make_persona(
        db,
        "Finance",
        w.model_b.id,
        enabled=target_persona_enabled,
        description="Money questions",
    )

    w.skill_a = await _make_skill(db, w.persona_a, w.server.id, "sales-skill")
    w.finance_server = await _make_mcp_server(db, capability_manifest=_manifest("finance_tool"))
    await attach_server(db, w.persona_b.id, w.finance_server.id, None)

    w.user = await _make_role_user(db)
    await connect(db, w.user.id, w.persona_a.id)
    if connect_target:
        await connect(db, w.user.id, w.persona_b.id)
    return w


def _target(persona: Persona) -> ConsultTarget:
    return ConsultTarget(
        persona_id=persona.id,
        persona_name=persona.name,
        description=persona.description or persona.name,
    )


def _consultable_for(w: _World):
    return (_target(w.persona_b),)


def _b(w: _World) -> str:
    return str(w.persona_b.id)


# ---------------------------------------------------------------------------
# I1 + I3 — the target's own tool call is still gated under the invoking
# user's access at call time (no privilege escalation), and the
# cross-persona turn's steps carry two distinct skill_group values.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consult_nested_call_rechecked_under_invoking_user(db):
    """The consult guard passes (the user IS connected to Finance), then the
    user is disconnected before the nested run's own tool call —
    check_skill_access denies it from INSIDE the nested run, proving the
    consult runs under the INVOKING USER's own, live access, never an
    elevated/service identity (I1). The whole turn ends as a raw
    RBACDeniedError, exactly like any other per-call denial."""
    w = await _build_world(db)

    call_n = [0]

    def outer_fn(messages, info):
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="sales-skill", args={})])
        return _consult(_b(w), "how much did we spend?")

    async def nested_fn(messages, info):
        # Access changes after the consult guard, before the nested call.
        await _disconnect(db, w.user.id, w.persona_b.id)
        return ModelResponse(parts=[ToolCallPart(tool_name="finance_tool", args={})])

    async def _resolve_model(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        return FunctionModel(nested_fn)

    audit_event_id = uuid4()

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        with pytest.raises(RBACDeniedError) as exc_info:
            await w.outer().run(
                user_id=w.user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="handle this",
                db=db,
                consultable=_consultable_for(w),
            )

    # The nested persona-direct call names no skill.
    assert exc_info.value.skill_name is None
    assert exc_info.value.persona_name == "Finance"

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    # 3 steps: the outer's own successful call, consult_persona's own row
    # (ERROR — the nested run it delegated to didn't complete, see
    # `_execute_consult_call`'s docstring on why this is deliberately
    # generic rather than repeating the nested denial's message), and the
    # nested run's OWN rbac_denied step for its attached tool.
    assert [s.status for s in steps] == [
        AuditStepStatus.SUCCESS.value,
        AuditStepStatus.ERROR.value,
        AuditStepStatus.RBAC_DENIED.value,
    ]
    assert steps[0].skill_name == "sales-skill"
    assert steps[0].skill_group == "Sales Ops"
    assert steps[1].skill_name == CONSULT_PERSONA_TOOL_NAME
    # The consult step's `skill_group` is the target PERSONA's name — the
    # same vocabulary as every nested step's own `skill_group` column since
    # (step rows' skill_group = the persona the call ran under).
    assert steps[1].skill_group == "Finance"
    assert steps[1].mcp_server == "Finance"
    assert steps[2].skill_name is None
    assert steps[2].mcp_tool == "finance_tool"
    # I3: the SAME turn's steps carry TWO distinct skill_group values.
    assert steps[2].skill_group == "Finance"
    assert steps[0].skill_group != steps[2].skill_group
    # position is monotonic across the whole cross-persona turn.
    assert [s.position for s in steps] == [0, 1, 2]


# ---------------------------------------------------------------------------
# I6 + trace ordering — a successful consult is relayed in the outer
# persona's own voice; PERSONA_CONSULTED goes started -> success with the
# right tool_calls count.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consult_success_relays_in_own_voice_and_traces(db):
    """Both personas selected; routing picks Sales Ops, whose own run
    consults Finance. Finance's own run calls its attached tool and its
    final text is the consult's result (no synthesis call);
    Sales Ops relays it in its own voice as the turn's answer."""
    w = await _build_world(db)
    supervisor_model = await _make_model(db, w.provider.id)
    await _set_supervisor_model(db, supervisor_model.id)
    conversation = await conversation_selecting(db, w.user.id, w.persona_a.id, w.persona_b.id)

    outer_call_n = [0]
    outer_saw: list[str] = []

    def outer_fn(messages, info):
        outer_call_n[0] += 1
        if outer_call_n[0] == 1:
            return _consult(_b(w), "what did we spend on ads?")
        for m in messages:
            for part in getattr(m, "parts", []):
                outer_saw.append(str(getattr(part, "content", "")))
        return ModelResponse(
            parts=[TextPart(content="I checked with Finance — we spent $4,200 on ads.")]
        )

    nested_call_n = [0]

    def nested_fn(messages, info):
        nested_call_n[0] += 1
        if nested_call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="finance_tool", args={})])
        return ModelResponse(parts=[TextPart(content="We spent $4,200 on ads last month.")])

    def supervisor_fn(messages, info):
        return ModelResponse(
            parts=[ToolCallPart(tool_name="route", args={"persona_id": str(w.persona_a.id)})]
        )

    async def _resolve_model(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        if model_id == w.model_b.id:
            return FunctionModel(nested_fn)
        return FunctionModel(supervisor_fn)

    sales_server = await _make_mcp_server(db, capability_manifest=_manifest("sales_tool"))
    await attach_server(db, w.persona_a.id, sales_server.id, None)
    audit_event_id = uuid4()
    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        result = await Supervisor().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=1,
            message="what did marketing spend?",
            db=db,
            conversation_id=conversation.id,
        )

    # I6: the FINAL answer is the OUTER persona's own text, grounded in the
    # consult's result, in its own voice.
    assert result.response == "I checked with Finance — we spent $4,200 on ads."
    assert any("We spent $4,200 on ads last month." in p for p in outer_saw)
    assert set(vars(result)) == {
        "response",
        "persona_id",
        "persona_name",
        "skill_name",
        "mcp_server_name",
        "mcp_server_id",
        "mcp_tool",
        "arguments",
        "tool_result",
        "clarification_request",
        "next_sequence",
        "usage",
        "dispatch_via",
        "policy_blocked",
        "tool_less",
        "cut_off",
        "chain_done",
        "chain_more",
    }
    assert result.persona_id == w.persona_a.id
    assert result.cut_off is None
    # the turn-level `audit_tool_calls.mcp_server` column —
    # for a consult, the consulted persona's name.
    assert result.mcp_server_name == "Finance"

    await _drain_background_tasks()
    events = await _trace_events(db, audit_event_id)
    consulted = [e for e in events if e.event_type == TraceEventType.PERSONA_CONSULTED.value]
    assert [e.payload["status"] for e in consulted] == ["started", "success"]
    assert consulted[-1].payload["tool_calls"] == 1
    assert consulted[0].payload == {
        "target_persona_id": str(w.persona_b.id),
        "target_persona_name": "Finance",
        "target_skill_id": None,
        "status": "started",
        "tool_calls": 0,
    }

    steps = await _steps_for(db, audit_event_id)
    nested_step = next(s for s in steps if s.mcp_tool == "finance_tool")
    assert nested_step.skill_name is None
    assert nested_step.skill_group == "Finance"
    consult_step = next(s for s in steps if s.skill_name == CONSULT_PERSONA_TOOL_NAME)
    assert consult_step.skill_group == "Finance"
    assert consult_step.mcp_server == "Finance"
    assert consult_step.arguments == {"persona": _b(w), "question": "what did we spend on ads?"}
    assert all(s.status == AuditStepStatus.SUCCESS.value for s in steps)


# ---------------------------------------------------------------------------
# Denied consult — redaction shape: the target's SKILL name never appears in any
# trace payload for the turn; the target's persona name may.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consult_denied_not_connected_and_skill_names_never_leak(db):
    """The target was offered (the ConsultTarget exists) but the invoking
    user is not connected to any persona offering it: the consult-time
    guard re-reads access fresh and denies (I1/I2)."""
    w = await _build_world(db, connect_target=False)

    def outer_fn(messages, info):
        return _consult(_b(w), "how much did we spend?")

    async def _resolve_model(model_id, _db):
        return FunctionModel(outer_fn)

    audit_event_id = uuid4()

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model):
        with pytest.raises(RBACDeniedError) as exc_info:
            await w.outer().run(
                user_id=w.user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="handle this",
                db=db,
                consultable=_consultable_for(w),
            )

    # The exception's `persona_name`/`skill_name` are the admin-audit-only
    # channel (`audit_tool_calls.skill_group`/`skill_name`'s source).
    assert exc_info.value.persona_name == "Finance"
    assert exc_info.value.skill_name is None

    await _drain_background_tasks()
    events = await _trace_events(db, audit_event_id)
    payloads_json = [json.dumps(e.payload) for e in events]
    # Nothing of the target's own run is on the stream — its tool name
    # never appears (the stream-wide assertion shape).
    assert not any("finance_tool" in p for p in payloads_json)
    # The persona name MAY appear — the redaction rule explicitly permits
    # it (it's already what the tool description offered the model).
    rbac_denied_events = [e for e in events if e.event_type == TraceEventType.RBAC_DENIED.value]
    assert [e.payload for e in rbac_denied_events] == [{"persona_name": "Finance"}]

    consulted = [e for e in events if e.event_type == TraceEventType.PERSONA_CONSULTED.value]
    # "started" is only emitted once the guards
    # have PASSED — this attempt is refused at the access guard itself, so
    # there is no "started" event for a consult that never happened.
    assert [e.payload["status"] for e in consulted] == ["rbac_denied"]

    steps = await _steps_for(db, audit_event_id)
    assert [s.status for s in steps] == [AuditStepStatus.RBAC_DENIED.value]
    assert steps[0].skill_name == CONSULT_PERSONA_TOOL_NAME
    assert steps[0].skill_group == "Finance"


@pytest.mark.asyncio
async def test_consult_disabled_target_persona_refused(db):
    """The user IS connected to the target persona but it is disabled
    (``personas.enabled``) — still refused at the consult guard
    (mirrors the enabled-axis gate for automations)."""
    w = await _build_world(db, target_persona_enabled=False)

    def outer_fn(messages, info):
        return _consult(_b(w), "how much did we spend?")

    async def _resolve_model(model_id, _db):
        return FunctionModel(outer_fn)

    audit_event_id = uuid4()

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model):
        with pytest.raises(RBACDeniedError):
            await w.outer().run(
                user_id=w.user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="handle this",
                db=db,
                consultable=_consultable_for(w),
            )

    await _drain_background_tasks()
    consulted = [
        e
        for e in await _trace_events(db, audit_event_id)
        if e.event_type == TraceEventType.PERSONA_CONSULTED.value
    ]
    assert [e.payload["status"] for e in consulted] == ["rbac_denied"]


# ---------------------------------------------------------------------------
# Nesting refused — a consulted skill's own run never registers
# consult_persona (I4's "never nested" half).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consult_nesting_refused_no_consult_tool_for_nested_run(db):
    w = await _build_world(db)

    outer_call_n = [0]

    def outer_fn(messages, info):
        outer_call_n[0] += 1
        if outer_call_n[0] == 1:
            return _consult(_b(w), "how much did we spend?")
        return ModelResponse(parts=[TextPart(content="outer done")])

    def nested_fn(messages, info):
        return ModelResponse(parts=[TextPart(content="nested done, no tool call")])

    async def _resolve_model(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        return FunctionModel(nested_fn)

    captured_tool_names: list[list[str]] = []

    def _capture_agent(model_arg, *, tools=(), **kwargs):
        # `read_more` is registered with every loop but offered to
        # the model only once a result was cut: not part of this check.
        captured_tool_names.append(sorted(t.name for t in tools if t.name != "read_more"))
        from pydantic_ai import Agent

        return Agent(model_arg, tools=tools, **kwargs)

    audit_event_id = uuid4()

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.Agent", side_effect=_capture_agent),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        await w.outer().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="handle this",
            db=db,
            consultable=_consultable_for(w),
        )

    # Outer's own tool loop offers consult_persona alongside its own skill;
    # the NESTED (Finance) run registers its own attached tool only.
    assert captured_tool_names == [
        sorted([CONSULT_PERSONA_TOOL_NAME, "sales-skill"]),
        ["finance_tool"],
    ]


# ---------------------------------------------------------------------------
# Targets — the conversation's other live-selected personas.
# ---------------------------------------------------------------------------


async def _run_supervisor_capturing_consult_schema(
    db: AsyncSession, w: _World, *selected: Persona
) -> list[dict]:
    """Run a real Supervisor turn over a conversation selecting *selected*
    (routed to persona_a when there are several), whose run answers without
    calling anything; return every consult_persona schema registered."""
    supervisor_model = await _make_model(db, w.provider.id)
    await _set_supervisor_model(db, supervisor_model.id)
    conversation = await conversation_selecting(db, w.user.id, *(p.id for p in selected))

    def route_fn(messages, info):
        return ModelResponse(
            parts=[ToolCallPart(tool_name="route", args={"persona_id": str(w.persona_a.id)})]
        )

    def outer_fn(messages, info):
        return ModelResponse(parts=[TextPart(content="no consult needed")])

    async def _resolve_model(model_id, _db):
        if model_id == supervisor_model.id:
            return FunctionModel(route_fn)
        return FunctionModel(outer_fn)

    captured_schemas: list[dict] = []

    def _capture_agent(model_arg, *, tools=(), **kwargs):
        for t in tools:
            if t.name == CONSULT_PERSONA_TOOL_NAME:
                captured_schemas.append(t.function_schema.json_schema)
        from pydantic_ai import Agent

        return Agent(model_arg, tools=tools, **kwargs)

    sales_server = await _make_mcp_server(db, capability_manifest=_manifest("sales_tool"))
    await attach_server(db, w.persona_a.id, sales_server.id, None)
    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.Agent", side_effect=_capture_agent),
    ):
        await Supervisor().run(
            user_id=w.user.id,
            audit_event_id=uuid4(),
            sequence=1,
            message="anything?",
            db=db,
            conversation_id=conversation.id,
        )
    return captured_schemas


@pytest.mark.asyncio
async def test_consult_enum_lists_the_other_live_personas_only(db):
    """Selected: Sales Ops (answers) + Finance. Legal is connected but NOT
    selected, Ops is selected but disabled, HR is selected but never
    connected: the enum is exactly Finance."""
    w = await _build_world(db)
    model_c = await _make_model(db, w.provider.id)
    legal = await _make_persona(db, "Legal", model_c.id)
    ops = await _make_persona(db, "Ops", model_c.id, enabled=False)
    hr = await _make_persona(db, "HR", model_c.id)
    await connect(db, w.user.id, legal.id)
    await connect(db, w.user.id, ops.id)

    schemas = await _run_supervisor_capturing_consult_schema(
        db, w, w.persona_a, w.persona_b, ops, hr
    )

    assert len(schemas) == 1
    assert schemas[0]["properties"]["persona"]["enum"] == [_b(w)]


@pytest.mark.asyncio
async def test_consult_zero_targets_registers_no_consult_tool(db):
    """Re-keyed: one selected persona — no other persona to consult, so
    no consult_persona tool is registered at all."""
    w = await _build_world(db)

    schemas = await _run_supervisor_capturing_consult_schema(db, w, w.persona_a)

    assert schemas == []


# ---------------------------------------------------------------------------
# I4 — Handoff is bounded structurally.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consult_shared_tool_call_budget_exhausted_trips_limit(db):
    """The shared tool-call budget bounds the PRIMARY run's own calls PLUS a
    consult's nested calls as ONE pool, not two independent pools — under
    the answer's hard limit (the outer persona's own, 5 here;
    the consulted persona keeps the default 10, and its own higher limit
    does not widen the shared one). Outer makes 3 real skill calls, then
    consults (position 3); Finance attempts 2 calls of its own — the first
    (position 4) fits, the second (position 5) trips the shared cap."""
    w = await _build_world(db)
    w.persona_a.automation_tool_call_hard_limit = 5
    await db.flush()

    outer_call_n = [0]

    def outer_fn(messages, info):
        outer_call_n[0] += 1
        if outer_call_n[0] <= 3:
            # New arguments each call — three identical ones would end the
            # loop at the 3rd (the repeat-call guard).
            return ModelResponse(
                parts=[ToolCallPart(tool_name="sales-skill", args={"n": outer_call_n[0]})]
            )
        if outer_call_n[0] == 4:
            return _consult(_b(w), "check two things")
        return ModelResponse(parts=[TextPart(content="outer done")])

    def nested_fn(messages, info):
        return ModelResponse(parts=[ToolCallPart(tool_name="finance_tool", args={})])

    async def nested_stream_fn(messages, info):
        yield "partial answer from Finance"

    async def _resolve_model(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        return FunctionModel(nested_fn, stream_function=nested_stream_fn)

    audit_event_id = uuid4()

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        result = await w.outer().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="do three things then consult",
            db=db,
            consultable=_consultable_for(w),
        )

    # The turn as a whole did not crash — the nested run's own cap-exhaustion
    # is absorbed into an honest partial answer for the consult, and the
    # OUTER run finishes normally (its own budget was never itself
    # exceeded — only the SHARED downstream headroom was).
    assert result.stopped_early is False

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert [(s.position, s.skill_name, s.status) for s in steps] == [
        (0, "sales-skill", AuditStepStatus.SUCCESS.value),
        (1, "sales-skill", AuditStepStatus.SUCCESS.value),
        (2, "sales-skill", AuditStepStatus.SUCCESS.value),
        (3, CONSULT_PERSONA_TOOL_NAME, AuditStepStatus.SUCCESS.value),
        # Finance's own run calls its attached tool — no skill involved.
        (4, None, AuditStepStatus.SUCCESS.value),
        # A budget-denied call still writes its own step row (the
        # established chokepoint convention — see `_check_persona_tool_guards`).
        (5, None, AuditStepStatus.ERROR.value),
    ]
    # exactly ONE call actually succeeded inside the nested run.
    events = await _trace_events(db, audit_event_id)
    consulted = [e for e in events if e.event_type == TraceEventType.PERSONA_CONSULTED.value]
    assert consulted[-1].payload["tool_calls"] == 1


@pytest.mark.asyncio
async def test_consult_second_attempt_in_one_turn_refused(db):
    """MAX_HANDOFFS_PER_TURN == 1: a second consult_persona call in the SAME
    turn is refused via ModelRetry (self-correcting, not turn-ending — there
    is nothing privilege-sensitive about "you already handed off once")."""
    assert MAX_HANDOFFS_PER_TURN == 1, "test is calibrated to the real constant"
    w = await _build_world(db)

    outer_call_n = [0]

    def outer_fn(messages, info):
        outer_call_n[0] += 1
        if outer_call_n[0] in (1, 2):
            return _consult(_b(w), f"question {outer_call_n[0]}")
        return ModelResponse(parts=[TextPart(content="outer done")])

    def nested_fn(messages, info):
        return ModelResponse(parts=[TextPart(content="nested done, no tool needed")])

    async def _resolve_model(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        return FunctionModel(nested_fn)

    audit_event_id = uuid4()

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model):
        result = await w.outer().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="consult twice",
            db=db,
            consultable=_consultable_for(w),
        )

    # The model attempted a second consult and was refused, then gave up
    # gracefully — not a turn-ending exception.
    assert outer_call_n[0] >= 3
    assert result.stopped_early is False

    await _drain_background_tasks()
    events = await _trace_events(db, audit_event_id)
    consulted = [e for e in events if e.event_type == TraceEventType.PERSONA_CONSULTED.value]
    statuses = [e.payload["status"] for e in consulted]
    assert statuses.count("limit") == 1
    assert statuses.count("success") == 1

    steps = await _steps_for(db, audit_event_id)
    limit_steps = [s for s in steps if s.status == AuditStepStatus.ERROR.value]
    assert len(limit_steps) == 1
    assert "consultation" in limit_steps[0].response_summary.lower()


# ---------------------------------------------------------------------------
# Automations — no consult_persona for a pinned dispatch.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ai_step_dispatch_never_registers_consult_tool(db):
    """run_library_skill_step always calls PersonaSubagent.run with
    consultable=() — even when the owning user could otherwise reach a
    consult target through a normal chat turn."""
    w = await _build_world(db)
    await _set_supervisor_model(db, w.model_a.id)

    seen_tool_names: list[list[str]] = []
    call_n = [0]

    def tool_loop_fn(messages, info):
        seen_tool_names.append(sorted(t.name for t in info.function_tools))
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="sales-skill", args={})])
        return ModelResponse(parts=[TextPart(content="tool loop done")])

    def synth_fn(messages, info):
        return ModelResponse(parts=[TextPart(content="synthesised answer")])

    async def synth_stream_fn(messages, info):
        yield "synthesised answer"

    resolve_calls = {"n": 0}

    async def _resolve_model(model_id, _db):
        resolve_calls["n"] += 1
        if resolve_calls["n"] == 1:
            return FunctionModel(tool_loop_fn)
        return FunctionModel(synth_fn, stream_function=synth_stream_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.automations.ai_step_dispatch.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        await run_library_skill_step(
            db=db,
            owner_id=w.user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=w.skill_a.id,
            prompt="do the thing",
        )

    assert seen_tool_names, "the tool loop must have run at least once"
    assert seen_tool_names[0] == ["sales-skill"]


# ---------------------------------------------------------------------------
# Security and availability — a nested run's own
# exception must never leak the NESTED skill's name onto any trace payload
# or step summary, and the outer turn must survive it.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consult_nested_retry_exhaustion_never_leaks_tool_name(db, caplog):
    """Reproduction, re-keyed: the
    consulted persona attaches a tool declaring a REQUIRED arg. The nested
    model omits it on every attempt, so `_build_required_args_validator`'s
    `ModelRetry` is never satisfied, and pydantic-ai's own tool loop
    eventually raises `UnexpectedModelBehavior: Tool '<tool>' exceeded max
    retries` from INSIDE the nested run.

    `_execute_consult_call`'s generic `except Exception` branch must never
    persist `str(exc)`:
      - the nested tool's name never appears in a trace payload or a step
        summary;
      - the outer turn still completes normally (it must not die);
      - the real exception text is still available server-side (the log).
    """
    w = await _build_world(db)
    required_server = await _make_mcp_server(
        db, capability_manifest=_manifest_with_required("top_secret_payroll", "user_prompt")
    )
    await attach_server(db, w.persona_b.id, required_server.id, None)

    outer_fn = _one_shot_tool_call_fn(
        CONSULT_PERSONA_TOOL_NAME, {"persona": _b(w), "question": "run payroll"}
    )

    def nested_fn(messages, info):
        return ModelResponse(parts=[ToolCallPart(tool_name="top_secret_payroll", args={})])

    async def _resolve_model(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        return FunctionModel(nested_fn)

    audit_event_id = uuid4()

    with caplog.at_level(logging.ERROR):
        with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model):
            result = await w.outer().run(
                user_id=w.user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="handle this",
                db=db,
                consultable=_consultable_for(w),
            )

    assert result.stopped_early is False
    assert len(result.calls) == 1
    assert result.calls[0].tool_result == CONSULT_PERSONA_GENERIC_ERROR

    await _drain_background_tasks()
    events = await _trace_events(db, audit_event_id)
    steps = await _steps_for(db, audit_event_id)
    payloads_json = [json.dumps(e.payload) for e in events]
    summaries = [s.response_summary for s in steps]

    assert not any("top_secret_payroll" in p for p in payloads_json), payloads_json
    assert not any("top_secret_payroll" in s for s in summaries), summaries

    consult_step = next(s for s in steps if s.skill_name == CONSULT_PERSONA_TOOL_NAME)
    assert consult_step.status == AuditStepStatus.ERROR.value
    assert consult_step.response_summary == CONSULT_PERSONA_GENERIC_ERROR

    consulted = [e for e in events if e.event_type == TraceEventType.PERSONA_CONSULTED.value]
    assert consulted[-1].payload["status"] == "error"

    assert "top_secret_payroll" in caplog.text


@pytest.mark.asyncio
async def test_consult_provider_refusal_logs_one_warning_without_a_traceback(db, caplog):
    """The consulted persona's model is refused for good (credits
    depleted). The consult still becomes the graceful tool result, and the
    log carries ONE WARNING naming the cause — no traceback."""
    from pydantic_ai.exceptions import ModelHTTPError

    w = await _build_world(db)
    outer_fn = _one_shot_tool_call_fn(
        CONSULT_PERSONA_TOOL_NAME, {"persona": _b(w), "question": "anything"}
    )

    def nested_fn(messages, info):
        raise ModelHTTPError(
            status_code=402,
            model_name="nested",
            body={"error": {"status": "RESOURCE_EXHAUSTED", "message": "Credits depleted."}},
        )

    async def _resolve_model(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        return FunctionModel(nested_fn)

    with caplog.at_level(logging.INFO):
        with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model):
            result = await w.outer().run(
                user_id=w.user.id,
                audit_event_id=uuid4(),
                sequence=0,
                message="handle this",
                db=db,
                consultable=_consultable_for(w),
            )

    assert result.calls[0].tool_result == CONSULT_PERSONA_GENERIC_ERROR
    refused = [r for r in caplog.records if "model refused the request" in r.getMessage()]
    assert len(refused) == 1
    assert refused[0].levelno == logging.WARNING and not refused[0].exc_info
    assert "nested run for persona" in refused[0].getMessage()
    assert [r for r in own_records(caplog, "backend") if r.exc_info] == []


@pytest.mark.asyncio
async def test_consult_to_a_persona_whose_servers_are_all_disabled_answers(db):
    """Re-keyed: the consult guard passes and
    every server the target persona attaches is disabled. The nested run is
    tool-less — one model call with no tool set — and its text is the
    consult's result; the outer turn continues."""
    w = await _build_world(db)
    w.finance_server.enabled = False
    await db.flush()

    outer_fn = _one_shot_tool_call_fn(
        CONSULT_PERSONA_TOOL_NAME, {"persona": _b(w), "question": "anything?"}
    )
    nested_tools_seen: list[list[str]] = []

    def nested_fn(messages, info):
        nested_tools_seen.append([t.name for t in info.function_tools])
        return ModelResponse(parts=[TextPart(content="Finance says: nothing to report.")])

    async def _resolve_model(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        return FunctionModel(nested_fn)

    audit_event_id = uuid4()

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model):
        result = await w.outer().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="handle this",
            db=db,
            consultable=_consultable_for(w),
        )

    assert nested_tools_seen == [[]], "a tool-less nested run offers the model no tool"
    assert result.stopped_early is False
    assert len(result.calls) == 1
    assert result.calls[0].tool_result == "Finance says: nothing to report."
    assert result.calls[0].mcp_server_name == "Finance"

    await _drain_background_tasks()
    consulted = [
        e
        for e in await _trace_events(db, audit_event_id)
        if e.event_type == TraceEventType.PERSONA_CONSULTED.value
    ]
    assert [(e.payload["status"], e.payload["tool_calls"]) for e in consulted] == [
        ("started", 0),
        ("success", 0),
    ]


@pytest.mark.asyncio
async def test_consult_to_a_persona_with_no_tools_returns_its_answer(db):
    """Re-keyed: a consulted persona attaching nothing makes one
    model call under its own prompt, with no tool set; the answer is the
    consult's result (no step rows for the nested run — it made no call)."""
    w = await _build_world(db)
    tone = await _make_persona(db, "Tone", w.model_b.id, prompt="You rewrite text warmly.")
    await connect(db, w.user.id, tone.id)

    outer_fn = _one_shot_tool_call_fn(
        CONSULT_PERSONA_TOOL_NAME, {"persona": str(tone.id), "question": "warm up: hi."}
    )
    nested_seen: list[tuple[str, list[str]]] = []

    def nested_fn(messages, info):
        system = prompt_of(messages)
        nested_seen.append((system, [t.name for t in info.function_tools]))
        return ModelResponse(parts=[TextPart(content="Hello there, lovely to hear from you!")])

    async def _resolve_model(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        return FunctionModel(nested_fn)

    audit_event_id = uuid4()
    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model):
        result = await w.outer().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="make this warmer",
            db=db,
            consultable=(_target(tone),),
        )

    assert len(nested_seen) == 1
    system, tools = nested_seen[0]
    assert tools == []
    assert system.startswith("You rewrite text warmly.")
    assert result.calls[0].tool_result == "Hello there, lovely to hear from you!"

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert [(s.skill_name, s.status) for s in steps] == [
        (CONSULT_PERSONA_TOOL_NAME, AuditStepStatus.SUCCESS.value)
    ]


# ---------------------------------------------------------------------------
# (extended) — a nested
# dispatch's own OAuthConsentRequired/OAuthTransientError/CredentialRequired
# are control-flow signals, not failures: they must propagate out of the
# OUTER `PersonaSubagent.run` call unchanged, exactly like the
# RBAC/ceiling/undeclared-tool set does, never be absorbed into
# `_execute_consult_call`'s generic graceful-failure branch. Swallowing
# one would make a per-user-auth skill reachable only via a consult
# permanently unusable — the popup (`backend/api/chat.py`'s handlers) is
# the ONLY path that ever obtains consent/credentials.
# ---------------------------------------------------------------------------


def _nested_calls_finance(w: _World):
    outer_fn = _one_shot_tool_call_fn(
        CONSULT_PERSONA_TOOL_NAME, {"persona": _b(w), "question": "run payroll"}
    )

    def nested_fn(messages, info):
        return ModelResponse(parts=[ToolCallPart(tool_name="finance_tool", args={})])

    async def _resolve_model(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        return FunctionModel(nested_fn)

    return _resolve_model


@pytest.mark.asyncio
async def test_consult_nested_oauth_consent_required_propagates_out_of_outer_run(db):
    """The nested run's own dispatch raises `OAuthConsentRequired` — it must
    escape the OUTER `run()` call unchanged (type preserved, same instance
    re-raised)."""
    w = await _build_world(db)

    consent_exc = OAuthConsentRequired(uuid4(), "Finance MCP Server")

    async def _raise_consent(*args, **kwargs):
        raise consent_exc

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_nested_calls_finance(w)),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_raise_consent),
    ):
        with pytest.raises(OAuthConsentRequired) as exc_info:
            await w.outer().run(
                user_id=w.user.id,
                audit_event_id=uuid4(),
                sequence=0,
                message="handle this",
                db=db,
                consultable=_consultable_for(w),
            )

    # The exact instance escapes unchanged — nothing wraps or replaces it.
    assert exc_info.value is consent_exc


@pytest.mark.asyncio
async def test_consult_nested_oauth_transient_error_propagates_out_of_outer_run(db):
    """Same as above, for `OAuthTransientError` (token-refresh failure)."""
    w = await _build_world(db)

    async def _raise_transient(*args, **kwargs):
        raise OAuthTransientError("token refresh failed: IdP unreachable")

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_nested_calls_finance(w)),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_raise_transient),
    ):
        with pytest.raises(OAuthTransientError):
            await w.outer().run(
                user_id=w.user.id,
                audit_event_id=uuid4(),
                sequence=0,
                message="handle this",
                db=db,
                consultable=_consultable_for(w),
            )


@pytest.mark.asyncio
async def test_consult_nested_credential_required_propagates_out_of_outer_run(db):
    """The nested dispatch's per-user credential lookup raises
    `CredentialRequired` — the same pass-through requirement."""
    w = await _build_world(db)

    cred_exc = CredentialRequired(w.server.id, w.server.display_name, "api_key")

    async def _raise_cred(*args, **kwargs):
        raise cred_exc

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_nested_calls_finance(w)),
        patch("backend.agents.groups.base.resolve_dispatch_auth_headers", side_effect=_raise_cred),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        with pytest.raises(CredentialRequired) as exc_info:
            await w.outer().run(
                user_id=w.user.id,
                audit_event_id=uuid4(),
                sequence=0,
                message="handle this",
                db=db,
                consultable=_consultable_for(w),
            )

    assert exc_info.value is cred_exc


# ---------------------------------------------------------------------------
# Pin the two members of the "fatal per I2"
# tuple that were mutation-undetected.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consult_nested_autonomy_ceiling_error_propagates_out_of_outer_run(db):
    """Under a `read_only` ceiling, the consulted persona's attached tool is
    unclassified (no read-only annotation — fail-safe: treated as
    mutating), so the nested run's OWN call trips `AutonomyCeilingError`
    from INSIDE its per-call chokepoint. It must end the OUTER turn, not
    become a graceful `consult_persona` tool result."""
    w = await _build_world(db)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_nested_calls_finance(w)),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        async with ceiling_context("read_only"):
            with pytest.raises(AutonomyCeilingError):
                await w.outer().run(
                    user_id=w.user.id,
                    audit_event_id=uuid4(),
                    sequence=0,
                    message="handle this",
                    db=db,
                    consultable=_consultable_for(w),
                )


@pytest.mark.asyncio
async def test_consult_nested_undeclared_tool_error_propagates_out_of_outer_run(db):
    """The nested run's own dispatch is patched to raise `UndeclaredToolError`
    directly — it must end the OUTER turn, not become a graceful
    `consult_persona` tool result."""
    w = await _build_world(db)

    async def _raise_undeclared(*args, **kwargs):
        raise UndeclaredToolError("Tool 'finance_tool' is not in the declared tool set")

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_nested_calls_finance(w)),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_raise_undeclared),
    ):
        with pytest.raises(UndeclaredToolError):
            await w.outer().run(
                user_id=w.user.id,
                audit_event_id=uuid4(),
                sequence=0,
                message="handle this",
                db=db,
                consultable=_consultable_for(w),
            )


# ---------------------------------------------------------------------------
# An out-of-enum skill is
# rejected cleanly, first by the validator, then (defence in depth) by
# `_execute_consult_call`'s own `.get()` fallback.
# ---------------------------------------------------------------------------


def _out_of_enum_outer():
    outer_call_n = [0]

    def outer_fn(messages, info):
        outer_call_n[0] += 1
        if outer_call_n[0] == 1:
            return _consult(str(uuid4()), "hi")
        return ModelResponse(parts=[TextPart(content="gave up on nonexistent")])

    return outer_fn, outer_call_n


@pytest.mark.asyncio
async def test_consult_out_of_enum_skill_self_corrects(db):
    """An out-of-enum `skill` argument produces a clean, self-correcting
    `ModelRetry` — never a crash — regardless of which layer rejects it
    (see the next test for the one that targets the validator layer)."""
    w = await _build_world(db)
    outer_fn, outer_call_n = _out_of_enum_outer()

    async def _resolve_model(model_id, _db):
        return FunctionModel(outer_fn)

    audit_event_id = uuid4()

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model):
        result = await w.outer().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="handle this",
            db=db,
            consultable=_consultable_for(w),
        )

    assert outer_call_n[0] == 2
    assert result.stopped_early is False

    await _drain_background_tasks()
    # Neither layer's rejection writes a PERSONA_CONSULTED event or a step
    # row — the only events for this turn are pydantic-ai's own generic
    # `output_validation_retry` and the run's `llm_step_models` row naming
    # its model.
    events = await _trace_events(db, audit_event_id)
    steps = await _steps_for(db, audit_event_id)
    assert [e.event_type for e in events] == [
        TraceEventType.OUTPUT_VALIDATION_RETRY.value,
        TraceEventType.LLM_STEP_MODELS.value,
    ]
    assert steps == []


@pytest.mark.asyncio
async def test_consult_out_of_enum_rejected_before_dispatch_by_validator(db):
    """`_build_consult_args_validator`'s enum-membership check rejects an
    out-of-enum `skill` BEFORE `_execute_consult_call` is ever invoked
    (patched here as a probe)."""
    w = await _build_world(db)
    outer_fn, _n = _out_of_enum_outer()

    async def _resolve_model(model_id, _db):
        return FunctionModel(outer_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch.object(PersonaSubagent, "_execute_consult_call", new_callable=AsyncMock) as probe,
    ):
        await w.outer().run(
            user_id=w.user.id,
            audit_event_id=uuid4(),
            sequence=0,
            message="handle this",
            db=db,
            consultable=_consultable_for(w),
        )

    probe.assert_not_called()


# ---------------------------------------------------------------------------
# Determinism — RETIRED (decided
# 2026-09-15): colliding persona display names can no longer be constructed
# (migration 0099's unique index on lower(personas.name)): the
# consult enum is keyed on skill slugs, which are unique too.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# "started" is only emitted once the guards
# have actually passed.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consult_started_only_emitted_after_guards_pass(db):
    """A refused consult attempt (I4's one-handoff-per-turn budget, tripped
    by the SECOND attempt below) must never flash a "started" event for a
    consult that never happened."""
    w = await _build_world(db)

    outer_call_n = [0]

    def outer_fn(messages, info):
        outer_call_n[0] += 1
        if outer_call_n[0] in (1, 2):
            return _consult(_b(w), f"question {outer_call_n[0]}")
        return ModelResponse(parts=[TextPart(content="outer done")])

    def nested_fn(messages, info):
        return ModelResponse(parts=[TextPart(content="nested done, no tool needed")])

    async def _resolve_model(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        return FunctionModel(nested_fn)

    audit_event_id = uuid4()

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model):
        await w.outer().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="consult twice",
            db=db,
            consultable=_consultable_for(w),
        )

    await _drain_background_tasks()
    events = await _trace_events(db, audit_event_id)
    consulted = [e for e in events if e.event_type == TraceEventType.PERSONA_CONSULTED.value]
    statuses = [e.payload["status"] for e in consulted]
    # Exactly ONE "started" — the refused second attempt never got one.
    assert statuses.count("started") == 1
    assert statuses.count("limit") == 1


# ---------------------------------------------------------------------------
# A skill tool name colliding with the
# reserved `consult_persona` name raises a clear domain error, not
# pydantic-ai's own opaque UserError.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consult_tool_name_collision_with_skill_raises_clear_error(db):
    """`backend/services/skills.py` reserves `consult_persona` (409), so this
    is structurally unreachable for anything written through the service
    layer. A skill literally named `consult_persona` (a direct ORM insert,
    simulating legacy/out-of-band data) routed on a turn with at least one
    consult target raises a clear `ReservedToolNameError`."""
    w = await _build_world(db)
    reserved = await _make_skill(db, w.persona_a, w.server.id, CONSULT_PERSONA_TOOL_NAME)

    def outer_fn(messages, info):
        return ModelResponse(parts=[TextPart(content="unused")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(outer_fn)

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model):
        with pytest.raises(ReservedToolNameError):
            await PersonaSubagent(w.persona_a.id, reserved.id).run(
                user_id=w.user.id,
                audit_event_id=uuid4(),
                sequence=0,
                message="handle this",
                db=db,
                consultable=_consultable_for(w),
            )
