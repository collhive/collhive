"""Integration tests for ai_step Source dispatch.

Covers:
  1. ``run_free_prompt_step`` runs as the owner's first connected, usable
     persona, with that persona's tools, its model writing the output
     (it was a tool-less call on the Supervisor
     model); an owner with no persona is refused before any model call.
  2. ``run_library_skill_step`` registers the pinned skill's own declared
     tools plus the run persona's attached ones — a second skill
     offered by the SAME persona is never offered to the model — and the
     persona's own text is the output.
  3. The non-negotiable invariant (spec): access
     (``check_skill_access``) and the automation autonomy ceiling still fire
     on a pinned ``library_skill`` dispatch, exactly as they do for normal
     routing — an unreachable skill is refused, and a mutating skill is
     refused under a read_only ceiling.
     access is "one of the owner's connected personas offers the skill";
     in this file ``_make_group`` makes a PERSONA (skill groups are gone
     ), ``_make_skill(group_id=...)`` records the skill
     against that persona without offering it, ``_grant(group_id=...)``
     makes the persona offer every skill recorded against it and connects
     the user, and ``_grant(skill_id=...)`` only makes the skill's persona
     offer it — the equivalents of the legacy group and direct skill
     grants.
  4. ``backend/automations/runner.py::_execute_ai_step`` dispatches to the
     right helper based on the block's ``source`` (the runner-level wiring,
     not just the dispatch helpers in isolation).
  5. The seeded "Daily Digest" block is idempotent across repeated
     ``seed_automation_blocks()`` calls and is a ``source=free_prompt``
     block with no ``source_skill_id``.
  6. Chat Policy (fifth rebuild, 2026-08-29 —
     ai_step_dispatch.py's module docstring has the full four-attempt
     history): the guard now screens the ai_step's FULLY RENDERED PROMPT —
     no subset, no provenance tracking. A blacklisted string ANYWHERE in
     the prompt blocks the run (``policy_blocked=True``), including the
     admin's own ``config.prompt_template`` text (a REVERSAL of the old
     "admin text is exempt" behaviour — see the tests named
     ``..._admin_template_...`` below); a disabled/unset policy never calls
     the guard at all (zero cost); a guard exception fails OPEN (the run
     proceeds); both ``free_prompt`` and ``library_skill`` are covered,
     including that a blocked ``library_skill`` run never reaches the tool
     loop's model. A later section drives the REAL graph executor
     (``run_graph``) through all five bypass shapes the four earlier,
     deleted mechanisms fell to.

Tests drive real ``PersonaSubagent``/pydantic-ai machinery (``FunctionModel``),
mocking only the true external seams: ``resolve_model`` and the MCP tool
call — mirrors ``test_multi_step_subagent.py``'s discipline.
"""

import asyncio
import os
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import delete, select, text
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.agents.automation_ctx import ceiling_context
from backend.agents.chat_policy import _PolicyVerdict
from backend.agents.exceptions import RBACDeniedError, SkillUnavailableError
from backend.agents.groups.base import AutonomyCeilingError, PersonaSubagent, SubagentRunResult
from backend.automations.ai_step_dispatch import (
    run_free_prompt_step,
    run_library_skill_step,
)
from backend.automations.graph_runner import run_graph
from backend.automations.runner import _execute_ai_step, _UnattendedRunNeedsAttention
from backend.constants import AI_STEP_TOOL_LESS_PREFIX, DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AiStepSource,
    AutomationBlockKind,
    AutomationBlockSubtype,
    AutomationStatus,
    AutomationTrigger,
    MaxAutonomy,
    PathWhen,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationEdge,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationPath,
    AutomationStep,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.conversations import Conversation, Message
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.db.models.personas import Persona, UserPersona
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.services._conversations_crypto import decrypt_message_content
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.fixtures.persona_access import connect, offer_skill, set_persona_models
from backend.tests.integration.conftest import _current_test_session

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY

_DISPATCH = "backend.automations.ai_step_dispatch"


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
        kind="openai_compatible", name=f"test-provider-{uuid4()}", base_url="https://example.com"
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


async def _set_supervisor_model(db: AsyncSession, model_id: uuid.UUID) -> None:
    config = await db.get(SystemConfig, 1)
    if config is None:
        db.add(SystemConfig(id=1, platform_version="0.0.0"))
    await db.flush()
    await set_system_models(db, "supervisor", model_id)


async def _enable_chat_policy_blacklist(
    db: AsyncSession, *, blacklist: str, refusal_message: str = "Sorry, I can't help with that."
) -> None:
    """Global chat-policy default (no per-role override row) — the fallback
    path ``resolve_effective_policy`` uses when the user's role has none."""
    config = await db.get(SystemConfig, 1)
    assert config is not None, "call _set_supervisor_model first"
    config.chat_policy_enabled = True
    config.chat_policy_blacklist = blacklist
    config.chat_policy_refusal_message = refusal_message
    await db.flush()


# Skill id -> the persona `_make_skill` recorded it against
# (the stand-in for the legacy `skills.group_id`).
_SKILL_PERSONA: dict[uuid.UUID, uuid.UUID] = {}


async def _make_group(db: AsyncSession, model_id: uuid.UUID) -> Persona:
    """A persona standing in for the legacy skill group."""
    persona = Persona(name=f"persona-{uuid4()}")
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, model_id)
    return persona


async def _persona_row(db: AsyncSession, persona_id: uuid.UUID) -> Persona:
    persona = await db.get(Persona, persona_id)
    assert persona is not None
    return persona


async def _make_mcp_server(db: AsyncSession) -> McpServer:
    server = McpServer(
        display_name=f"Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    return server


async def _make_skill(
    db: AsyncSession,
    group_id: uuid.UUID,
    server_id: uuid.UUID,
    name: str,
    *,
    mcp_tool: str = "test_tool",
    mutating: bool | None = None,
) -> Skill:
    skill = Skill(
        name=name,
        display_name=name,
        enabled=True,
    )
    db.add(skill)
    await db.flush()
    _SKILL_PERSONA[skill.id] = group_id
    db.add(
        SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool=mcp_tool, mutating=mutating)
    )
    await db.flush()
    return skill


async def _make_role_user(db: AsyncSession) -> User:
    await db.flush()
    user = User(
        email=f"user-{uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _grant(db: AsyncSession, user_id: uuid.UUID, *, group_id=None, skill_id=None) -> None:
    """Equivalents of the legacy grants.

    *group_id* (a persona id): the persona offers every skill recorded
    against it and *user_id* is connected to it. *skill_id*: the skill's
    persona offers it — nobody is connected, so on its own it reaches no one
    (the legacy "direct skill grant without the group grant")."""
    if group_id is not None:
        for sid, pid in _SKILL_PERSONA.items():
            if pid == group_id:
                await offer_skill(db, group_id, sid)
        await connect(db, user_id, group_id)
    if skill_id is not None:
        await offer_skill(db, _SKILL_PERSONA[skill_id], skill_id)


class _FakeAutomation:
    """Minimal stand-in for an Automation row — _execute_ai_step only reads
    .id (for the audit write, which is itself mocked in these tests)."""

    def __init__(self) -> None:
        self.id = uuid4()


# ---------------------------------------------------------------------------
# 1. free_prompt runs as the owner's first persona, with its tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_free_prompt_step_runs_as_the_owners_first_persona_with_its_tools(db):
    """A ``free_prompt`` step of the owner's own
    automation is a persona turn — their FIRST connected, usable persona
    (picker order; a later-created one is not used), its attached tools
    offered, ITS model writing the output. Was: a tool-less call on the
    Supervisor model (``test_free_prompt_step_registers_zero_tools``)."""
    from backend.tests.fixtures.persona_access import attach_server
    from backend.tests.integration.test_persona_routing import _make_server

    provider = await _make_provider(db)
    supervisor_model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, supervisor_model.id)
    persona_model = await _make_model(db, provider.id)
    first = await _make_group(db, persona_model.id)
    server = await _make_server(db, "t_alpha")
    await attach_server(db, first.id, server.id, None)
    later = await _make_group(db, supervisor_model.id)
    # Distinct creation times (one transaction would give both the same
    # `now()`): picker order is `created_at`, and `later` is newer.
    first.created_at = datetime(2020, 1, 1, tzinfo=UTC)
    later.created_at = datetime(2020, 1, 2, tzinfo=UTC)
    await db.flush()
    user = await _make_role_user(db)
    await connect(db, user.id, first.id)
    await connect(db, user.id, later.id)

    seen: list[tuple[uuid.UUID, list[str]]] = []

    async def _resolve_model(model_id, _db):
        def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            seen.append((model_id, sorted(t.name for t in info.function_tools)))
            return ModelResponse(parts=[TextPart(content="Here is your digest.")])

        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
    ):
        result = await run_free_prompt_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            prompt="Summarise today.",
        )

    assert seen == [(persona_model.id, ["t_alpha"])]
    assert result.response == "Here is your digest."
    assert result.persona_id == first.id
    assert result.policy_blocked is False
    assert result.clarification_request is None


@pytest.mark.asyncio
async def test_free_prompt_step_with_no_persona_to_run_as_refuses_before_any_model_call(db):
    """An owner who reaches no persona has nothing to run a ``free_prompt``
    step as: ``NoRunPersonaError`` (an ``RBACDeniedError``) before any model
    call."""
    from backend.agents.exceptions import NoRunPersonaError

    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    disabled = await _make_group(db, model.id)
    disabled.enabled = False
    user = await _make_role_user(db)
    await connect(db, user.id, disabled.id)
    resolve = AsyncMock(side_effect=AssertionError("no model call"))

    with (
        patch("backend.agents.groups.base.resolve_model", resolve),
        patch(f"{_DISPATCH}.resolve_model", resolve),
        pytest.raises(NoRunPersonaError),
    ):
        await run_free_prompt_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            prompt="Summarise today.",
        )
    resolve.assert_not_called()


# ---------------------------------------------------------------------------
# 2. library_skill narrows the tool set to the pinned skill's declared tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_library_skill_step_narrows_tool_set_to_pinned_skill(db):
    """Two skills are offered by the same persona; pinning to skill_a must
    offer ONLY skill_a's tool — skill_b's is never registered, even though
    it is a normal, enabled skill the owner can reach."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill_a = await _make_skill(db, group.id, server.id, "skill-a", mutating=False)
    await _make_skill(db, group.id, server.id, "skill-b", mutating=False)
    user = await _make_role_user(db)
    # The owner is connected to the group's persona, which offers both.
    await _grant(db, user.id, group_id=group.id)

    seen_tool_names: list[list[str]] = []
    call_n = [0]

    def tool_loop_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen_tool_names.append(sorted(t.name for t in info.function_tools))
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="skill-a", args={})])
        return ModelResponse(parts=[TextPart(content="tool loop done")])

    def synth_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="synthesised answer")])

    async def synth_stream_fn(messages: list[ModelMessage], info: AgentInfo):
        # Supervisor._synthesise streams free text via agent.run_stream().
        yield "synthesised answer"

    calls = {"n": 0}

    async def _resolve_model(model_id, _db):
        calls["n"] += 1
        # Tool-loop call is call 1 (subagent, non-streaming); synthesis is
        # call 2 (supervisor answer model, streaming).
        if calls["n"] == 1:
            return FunctionModel(tool_loop_model_fn)
        return FunctionModel(synth_model_fn, stream_function=synth_stream_fn)

    async def _mcp_result(*args, **kwargs):
        return "tool result"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=skill_a.id,
            prompt="do the thing",
        )

    assert seen_tool_names, "the tool loop model was never invoked"
    assert all(names == ["skill-a"] for names in seen_tool_names), (
        f"the tool loop must offer ONLY skill-a's tool on every call; saw {seen_tool_names}"
    )
    # The persona's own final text is the output — no
    # synthesis on the Supervisor model.
    assert result.response == "tool loop done"
    assert result.skill_name == "skill-a"


@pytest.mark.asyncio
async def test_library_skill_step_offers_the_personas_attached_tools(db):
    """An employee's own automation runs its
    pinned skill as the first persona offering it, WITH that persona's
    attached tools — the persona attaches a server with `delete_everything`
    and `t_alpha`; the skill declares `t_alpha` (registered once, as the
    skill's). The owner is that persona's connected user, so the run is
    offered exactly what invoking the skill under it in chat would be.
    Was: ``test_library_skill_step_never_offers_the_personas_attached_tools``
    (the pinned skill's declared tools only)."""
    from backend.tests.fixtures.persona_access import attach_server
    from backend.tests.integration.test_persona_routing import _make_server

    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    server = await _make_server(db, "t_alpha", "delete_everything")
    await attach_server(db, group.id, server.id, None)
    skill = await _make_skill(db, group.id, server.id, "pinned-alpha", mcp_tool="t_alpha")
    user = await _make_role_user(db)
    await _grant(db, user.id, group_id=group.id)

    seen_tool_names: list[list[str]] = []

    def tool_loop_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen_tool_names.append(sorted(t.name for t in info.function_tools))
        return ModelResponse(parts=[TextPart(content="nothing to do")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(tool_loop_model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=skill.id,
            prompt="tidy up",
        )

    assert seen_tool_names == [["delete_everything", "pinned-alpha"]]
    assert result.persona_id == group.id
    assert result.response == "nothing to do"


@pytest.mark.asyncio
async def test_pinned_tool_less_skill_under_a_tool_attaching_persona_is_not_marked(db):
    """A pure-instruction skill pinned under a persona that attaches tools:
    the run is offered the persona's tool (an
    automation step runs with its persona's tools), and its answer is NOT
    marked ungrounded (the tool-less exemption, `AI_STEP_TOOL_LESS_PREFIX`: the
    skill declares no tools)."""
    from backend.tests.fixtures.persona_access import attach_server
    from backend.tests.integration.test_persona_routing import _make_server

    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    server = await _make_server(db, "t_alpha")
    await attach_server(db, group.id, server.id, None)
    skill = Skill(name=f"pure-{uuid4().hex[:8]}", display_name="Pure", enabled=True)
    db.add(skill)
    await db.flush()
    _SKILL_PERSONA[skill.id] = group.id
    user = await _make_role_user(db)
    await _grant(db, user.id, group_id=group.id)

    seen_tool_names: list[list[str]] = []

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen_tool_names.append(sorted(t.name for t in info.function_tools))
        return ModelResponse(parts=[TextPart(content="a drafted note")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=skill.id,
            prompt="draft a note",
        )

    assert seen_tool_names == [["t_alpha"]]
    assert result.response == "a drafted note"
    assert result.tool_less is False


# ---------------------------------------------------------------------------
# 3. Non-negotiable invariant: RBAC still fires on a pinned skill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_library_skill_step_still_denied_by_rbac_when_ungranted(db):
    """A skill named by source_skill_id that none of the owner's connected
    personas offers is still refused — pinning a skill via library_skill is
    not a way around access control."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "ungranted-skill", mutating=False)
    user = await _make_role_user(db)
    # Deliberately NOT reachable — no persona connection, no offer.

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(tool_name="ungranted-skill", args={})])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
    ):
        with pytest.raises(RBACDeniedError):
            await run_library_skill_step(
                db=db,
                owner_id=user.id,
                persona_id=None,
                audit_event_id=uuid4(),
                skill_id=skill.id,
                prompt="do the thing",
            )


@pytest.mark.asyncio
async def test_execute_ai_step_group_denied_library_skill_audits_rbac_denied(db):
    """A group-denied ``library_skill`` run must
    audit as ``AuditStatus.RBAC_DENIED`` — not the ``_execute_ai_step``-
    initialised ``AuditStatus.ERROR`` a plain re-raise would otherwise
    leave in place — and must emit an ``RBAC_DENIED`` trace event. This is
    a re-run, on the new automation path, of the exact defect
    already fixed once for chat: a skill-level ``RBACDeniedError`` fell
    through an uncaught branch and surfaced as "internal error", auditing
    as ``status=error`` instead of ``rbac_denied`` (see
    ``backend/api/chat.py``'s ``except UndeclaredToolError`` comment for the
    same shape spelled out in full). Drives the REAL
    ``run_library_skill_step`` through the REAL ``_execute_ai_step`` —
    nothing about the RBAC gate or the classification/audit tail is
    mocked; only the two telemetry sinks are patched, to capture what
    they were called with."""
    from backend.db.constants import AuditStatus, TraceEventType

    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "ungranted-lib-skill", mutating=False)
    user = await _make_role_user(db)
    # Deliberately NOT reachable — no persona connection, no offer.

    async def fake_persist(db, conversation, content, *, automation_run_id=None):
        pass

    audit_calls: list[dict] = []

    def fake_write_audit_event(**kwargs):
        audit_calls.append(kwargs)

    trace_calls: list[tuple] = []

    def fake_write_trace_event(audit_event_id, sequence, event_type, actor, payload=None):
        trace_calls.append((event_type, actor, payload))

    with (
        patch("backend.automations.runner.persist_user_message", side_effect=fake_persist),
        patch("backend.automations.runner.write_audit_event", side_effect=fake_write_audit_event),
        patch(f"{_DISPATCH}.write_trace_event", side_effect=fake_write_trace_event),
    ):
        with pytest.raises(RBACDeniedError):
            await _execute_ai_step(
                db,
                automation=_FakeAutomation(),
                automation_instance_id=uuid4(),
                owner_id=user.id,
                user_role_name="employee",
                conversation=object(),
                ceiling="read_only",
                prompt="do the thing",
                automation_run_id=uuid4(),
                trigger="scheduled",
                source=AiStepSource.LIBRARY_SKILL,
                source_skill_id=skill.id,
            )

    assert len(audit_calls) == 1
    assert audit_calls[0]["status"] == AuditStatus.RBAC_DENIED
    # sup_result is None on this denial (it raises before one
    # exists) — _execute_ai_step's `finally` must fall back to the name(s)
    # carried on the RBACDeniedError so this admin-facing audit row is
    # populated the same way the direct run_library_skill_step call above
    # already proved the exception itself carries them.
    # no connected persona offers the skill, so there is no persona to
    # attribute the denial to — only the skill is named.
    assert audit_calls[0]["skill_group"] is None
    assert audit_calls[0]["skill_name"] == "ungranted-lib-skill"

    assert len(trace_calls) == 1
    event_type, actor, payload = trace_calls[0]
    assert event_type == TraceEventType.RBAC_DENIED
    assert actor == "automation"
    assert payload == {"skill_id": str(skill.id)}


@pytest.mark.asyncio
async def test_library_skill_step_denied_by_group_gate_with_direct_skill_grant_but_no_group_grant(
    db,
):
    """The fix, isolated, restated: the skill IS offered
    by a persona (the twin of the legacy "direct skill grant") but the
    owner is NOT connected to it (no "group grant"). The pinned-skill gate
    must deny it, and — the load-bearing assertion — deny it BEFORE any
    model is ever resolved, so a denied run costs nothing."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "direct-grant-only-skill", mutating=False)
    user = await _make_role_user(db)
    # Offered by the persona ONLY — deliberately no connection.
    await _grant(db, user.id, skill_id=skill.id)

    resolve_model_calls: list[str] = []

    async def _resolve_model(model_id, _db):
        resolve_model_calls.append(str(model_id))
        raise AssertionError("resolve_model must never be called on a group-denied run")

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
    ):
        with pytest.raises(RBACDeniedError) as exc_info:
            await run_library_skill_step(
                db=db,
                owner_id=user.id,
                persona_id=None,
                audit_event_id=uuid4(),
                skill_id=skill.id,
                prompt="do the thing",
            )

    assert resolve_model_calls == [], "no model may be resolved on a group-denied run"
    assert exc_info.value.skill_display_name == "direct-grant-only-skill"
    # The exception also carries the admin-audit-only
    # skill_name (distinct from skill_display_name above, which is the
    # owner-facing channel). No persona is named: none of
    # the owner's connected personas offers the skill.
    assert exc_info.value.persona_name is None
    assert exc_info.value.skill_name == "direct-grant-only-skill"


@pytest.mark.asyncio
async def test_library_skill_step_succeeds_with_group_grant_alone(db):
    """The positive path, isolated: a connection to a persona that offers
    the skill (the twin of the legacy group grant) satisfies
    BOTH the pinned-skill gate and the per-call check_skill_access inside
    the tool loop — nothing else is required."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "group-only-skill", mutating=False)
    user = await _make_role_user(db)
    await _grant(db, user.id, group_id=group.id)

    call_n = [0]

    def tool_loop_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="group-only-skill", args={})])
        return ModelResponse(parts=[TextPart(content="tool loop done")])

    def synth_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="synthesised answer")])

    async def synth_stream_fn(messages: list[ModelMessage], info: AgentInfo):
        yield "synthesised answer"

    calls = {"n": 0}

    async def _resolve_model(model_id, _db):
        calls["n"] += 1
        if calls["n"] == 1:
            return FunctionModel(tool_loop_model_fn)
        return FunctionModel(synth_model_fn, stream_function=synth_stream_fn)

    async def _mcp_result(*args, **kwargs):
        return "tool result"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=skill.id,
            prompt="do the thing",
        )

    assert result.response == "tool loop done"
    assert result.skill_name == "group-only-skill"


# ---------------------------------------------------------------------------
# 3b. Non-negotiable invariant: the `enabled`-axis gate still fires on a
#     pinned skill — the enabled-axis twin of the access gate
#     tests immediately above. In chat, a disabled persona (its backing
#     group disabled) is never in a conversation's live selection and a
#     disabled skill is never registered as a tool (PersonaSubagent._load)
#     — a pinned
#     `library_skill` dispatch must refuse both, exactly like it refuses an
#     ungranted skill/group above.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pinned_personal_skill_of_another_user_audits_rbac_denied(db):
    """A pinned PERSONAL skill of ANOTHER user is refused as
    ``RBAC_DENIED`` — even though the pinning user is connected to its home
    persona — by the pinned-skill gate itself, never left to fall through
    to ``PersonaSubagent._load``'s ``NoSkillsConfiguredError``."""
    from backend.db.constants import AuditStatus
    from backend.tests.fixtures.persona_access import own_skill

    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    server = await _make_mcp_server(db)
    other = await _make_role_user(db)
    user = await _make_role_user(db)
    home = await _make_group(db, model.id)
    skill = await _make_skill(db, home.id, server.id, "their-personal-skill", mutating=False)
    await own_skill(db, skill, other.id, home.id)
    await connect(db, other.id, home.id)
    await connect(db, user.id, home.id)  # same persona: must not count

    audit_calls: list[dict] = []

    async def fake_persist(db, conversation, content, *, automation_run_id=None):
        pass

    with (
        patch("backend.automations.runner.persist_user_message", side_effect=fake_persist),
        patch(
            "backend.automations.runner.write_audit_event",
            side_effect=lambda **kw: audit_calls.append(kw),
        ),
        patch(f"{_DISPATCH}.write_trace_event"),
    ):
        with pytest.raises(RBACDeniedError):
            await _execute_ai_step(
                db,
                automation=_FakeAutomation(),
                automation_instance_id=uuid4(),
                owner_id=user.id,
                user_role_name="user",
                conversation=object(),
                ceiling="read_only",
                prompt="do the thing",
                automation_run_id=uuid4(),
                trigger="scheduled",
                source=AiStepSource.LIBRARY_SKILL,
                source_skill_id=skill.id,
            )

    assert [c["status"] for c in audit_calls] == [AuditStatus.RBAC_DENIED]


@pytest.mark.asyncio
async def test_pinned_personal_skill_runs_as_its_home_persona(db):
    """The owner's own automation pinning their
    PERSONAL skill runs AS the home persona (not any other persona the owner
    is connected to, even one created earlier): the registered tool is the
    skill's, the persona is the one the skill was taught on."""
    from backend.tests.fixtures.persona_access import attach_server, own_skill
    from backend.tests.integration.test_persona_routing import _make_server

    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    server = await _make_server(db, "test_tool")
    user = await _make_role_user(db)
    earlier = await _make_group(db, model.id)  # first in picker order
    home = await _make_group(db, model.id)
    await connect(db, user.id, earlier.id)
    await connect(db, user.id, home.id)
    await attach_server(db, home.id, server.id, None)  # the skill's tool is attached
    skill = await _make_skill(db, home.id, server.id, "my-personal-skill", mutating=False)
    await own_skill(db, skill, user.id, home.id)

    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="my-personal-skill", args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    async def _mcp_result(*args, **kwargs):
        return "tool result"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=skill.id,
            prompt="do the thing",
        )

    assert result.skill_name == "my-personal-skill"
    assert result.persona_id == home.id
    assert result.response == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["disconnected", "disabled"])
async def test_pinned_personal_skill_is_refused_when_dormant_naming_the_persona_only(db, how):
    """A dormant personal skill (owner disconnected from its home persona,
    or the persona disabled) refuses the step before any model call with
    ``PersonalSkillDormantError`` — the owner-facing text is the persona's
    name; back on reconnect/enable, the same step runs."""
    from backend.agents.exceptions import PersonalSkillDormantError
    from backend.tests.fixtures.persona_access import attach_server, own_skill
    from backend.tests.integration.test_persona_routing import _make_server

    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    server = await _make_server(db, "test_tool")
    user = await _make_role_user(db)
    home = await _make_group(db, model.id)
    skill = await _make_skill(db, home.id, server.id, "dormant-personal", mutating=False)
    await own_skill(db, skill, user.id, home.id)
    await connect(db, user.id, home.id)
    await attach_server(db, home.id, server.id, None)
    if how == "disconnected":
        await db.execute(
            delete(UserPersona).where(
                UserPersona.user_id == user.id, UserPersona.persona_id == home.id
            )
        )
    else:
        home.enabled = False
    await db.flush()

    async def _resolve_model(model_id, _db):
        raise AssertionError("no model may be resolved for a dormant personal skill")

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.write_trace_event"),
        pytest.raises(PersonalSkillDormantError) as exc_info,
    ):
        await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=skill.id,
            prompt="do the thing",
        )
    assert exc_info.value.persona_display_name == home.name

    # Back on reconnect / re-enable, the same step runs.
    if how == "disconnected":
        await connect(db, user.id, home.id)
    else:
        home.enabled = True
    await db.flush()
    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="dormant-personal", args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    async def _ok_model(model_id, _db):
        return FunctionModel(model_fn)

    async def _mcp_result(*args, **kwargs):
        return "tool result"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_ok_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_ok_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=skill.id,
            prompt="do the thing",
        )
    assert result.persona_id == home.id
    assert result.response == "done"


@pytest.mark.asyncio
async def test_library_skill_step_denied_when_persona_disabled(db):
    """A pinned skill whose only offering persona is DISABLED (its backing
    group disabled) must be refused, even though the owner is
    connected to that persona (i.e. access alone would allow it) — a
    disabled persona is never selectable in chat. Mirrors
    ``test_library_skill_step_denied_by_group_gate_with_direct_skill_grant_but_no_group_grant``'s
    load-bearing assertion: denied BEFORE any model is ever resolved, so a
    denied run costs nothing."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    group.enabled = False
    await db.flush()
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "disabled-group-skill", mutating=False)
    user = await _make_role_user(db)
    # Both grants present — RBAC alone would allow this. Only the
    # `enabled`-axis gate can refuse it.
    await _grant(db, user.id, group_id=group.id)
    await _grant(db, user.id, skill_id=skill.id)

    resolve_model_calls: list[str] = []

    async def _resolve_model(model_id, _db):
        resolve_model_calls.append(str(model_id))
        raise AssertionError("resolve_model must never be called on a disabled-group run")

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
    ):
        with pytest.raises(SkillUnavailableError) as exc_info:
            await run_library_skill_step(
                db=db,
                owner_id=user.id,
                persona_id=None,
                audit_event_id=uuid4(),
                skill_id=skill.id,
                prompt="do the thing",
            )

    assert resolve_model_calls == [], "no model may be resolved on a disabled-group run"
    # Pin `reason` at the PRIMARY raise site
    # itself, not only incidentally in the staleness test
    # (`test_library_skill_step_group_gate_reads_fresh_not_a_stale_identity_map`,
    # which asserts it as a secondary check on top of its own real point).
    assert exc_info.value.reason == "persona_disabled"
    assert exc_info.value.skill_display_name == "disabled-group-skill"
    # Both names are the offering persona's name (the persona
    # `_grant` created is named after the group's slug).
    persona = await _persona_row(db, group.id)
    assert exc_info.value.group_name == persona.name
    assert exc_info.value.group_display_name == persona.name
    assert exc_info.value.skill_name == "disabled-group-skill"


@pytest.mark.asyncio
async def test_library_skill_step_denied_when_skill_disabled(db):
    """A pinned skill that is itself DISABLED must be refused, even with an
    enabled persona the owner is connected to — a disabled skill is never
    registered as a tool in chat regardless of its group's state."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "disabled-skill", mutating=False)
    skill.enabled = False
    await db.flush()
    user = await _make_role_user(db)
    await _grant(db, user.id, group_id=group.id)
    await _grant(db, user.id, skill_id=skill.id)

    resolve_model_calls: list[str] = []

    async def _resolve_model(model_id, _db):
        resolve_model_calls.append(str(model_id))
        raise AssertionError("resolve_model must never be called on a disabled-skill run")

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
    ):
        with pytest.raises(SkillUnavailableError) as exc_info:
            await run_library_skill_step(
                db=db,
                owner_id=user.id,
                persona_id=None,
                audit_event_id=uuid4(),
                skill_id=skill.id,
                prompt="do the thing",
            )

    assert resolve_model_calls == [], "no model may be resolved on a disabled-skill run"
    # Pin `reason` at the PRIMARY raise site
    # itself, not only incidentally in the staleness test
    # (`test_library_skill_step_skill_gate_reads_fresh_not_a_stale_identity_map`,
    # which asserts it as a secondary check on top of its own real point).
    assert exc_info.value.reason == "skill_disabled"
    assert exc_info.value.skill_display_name == "disabled-skill"
    persona = await _persona_row(db, group.id)
    assert exc_info.value.group_name == persona.name
    assert exc_info.value.group_display_name == persona.name
    assert exc_info.value.skill_name == "disabled-skill"


@pytest.mark.asyncio
async def test_library_skill_step_succeeds_when_group_and_skill_enabled(db):
    """The positive control: an EXPLICITLY enabled group and skill (not
    merely the fixture defaults) proceed exactly as before — the
    `enabled`-axis gate must not refuse a legitimately available skill.
    Guards against an inverted condition (e.g. `if resolved_group.enabled:
    raise`) that the RBAC-focused tests above wouldn't catch, since they
    never exercise the allowed path through this gate."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    assert group.enabled is True
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "enabled-skill", mutating=False)
    assert skill.enabled is True
    user = await _make_role_user(db)
    await _grant(db, user.id, group_id=group.id)
    await _grant(db, user.id, skill_id=skill.id)

    loop_n = [0]

    def tool_loop_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        # New arguments each call: an identical call would be caught by the
        # repeat-call guard and end the loop at the 3rd.
        loop_n[0] += 1
        return ModelResponse(
            parts=[ToolCallPart(tool_name="enabled-skill", args={"page": loop_n[0]})]
        )

    def synth_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="synthesised answer")])

    async def synth_stream_fn(messages: list[ModelMessage], info: AgentInfo):
        yield "synthesised answer"

    calls = {"n": 0}

    async def _resolve_model(model_id, _db):
        calls["n"] += 1
        if calls["n"] == 1:
            return FunctionModel(tool_loop_model_fn)
        return FunctionModel(synth_model_fn, stream_function=synth_stream_fn)

    async def _mcp_result(*args, **kwargs):
        return "tool result"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=skill.id,
            prompt="do the thing",
        )

    assert result.response == "synthesised answer"
    assert result.skill_name == "enabled-skill"


# ---------------------------------------------------------------------------
# 3c. the `enabled`-axis gate must read a FRESH value,
#     not one cached in a session's identity map. `db.get()` (e.g.
#     `get_skill_by_id`) short-circuits on the
#     identity map WITHOUT re-querying once an object for that PK is
#     already loaded. `AsyncSessionLocal` is `expire_on_commit=False`
#     (`backend/db/session.py`), and the scheduler opens exactly ONE
#     session per batch of up to `AUTOMATION_SCHEDULER_BATCH` due
#     automations (`scheduler.py::_claim_and_run_batch`) — a group/skill
#     loaded early in a batch keeps its enabled=True snapshot for the rest
#     of the batch even if an admin disables it in between (a later
#     automation in the same batch, or a later `for_each` iteration of the
#     SAME automation, would still see the stale value under the un-fixed
#     code). Uses the `session_factory` fixture rather than the
#     single shared `db` fixture used everywhere above in this file — the
#     staleness this reproduces is fundamentally a TWO-SESSION phenomenon
#     (one session's identity map vs. another session's write), which a
#     single connection/session pair cannot exhibit.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_library_skill_step_group_gate_reads_fresh_not_a_stale_identity_map(
    session_factory,
):
    """Load the group on session A
    (so its `enabled=True` snapshot enters A's identity map), disable it
    via a DIFFERENT session B and commit, then run the gate on session A.

    Mutation-proved: reading `resolved_group.enabled` off the
    already-`db.get()`-loaded object (the pre-fix shape) turns this test
    red — session A's identity map serves the pre-disable `enabled=True`
    snapshot and the run proceeds (`resolve_model` gets called) instead of
    raising ``SkillUnavailableError``. Only a query that bypasses the
    identity map — `connected_personas_offering_skill`, a
    plain column-scalar `SELECT` of each offering persona's `enabled` — sees
    the fresh, disabled value."""
    async with session_factory() as db1:
        provider = await _make_provider(db1)
        model = await _make_model(db1, provider.id)
        await _set_supervisor_model(db1, model.id)
        group = await _make_group(db1, model.id)
        server = await _make_mcp_server(db1)
        skill = await _make_skill(db1, group.id, server.id, "stale-cache-skill", mutating=False)
        user = await _make_role_user(db1)
        await _grant(db1, user.id, group_id=group.id)
        await _grant(db1, user.id, skill_id=skill.id)
        await db1.commit()

        # Prime session A's identity map with the group at enabled=True —
        # an ORM-object read of `enabled` would serve this snapshot.
        primed = await db1.get(Persona, group.id)
        assert primed.enabled is True

        # A DIFFERENT session disables the group and commits — "an admin
        # disables it mid-batch".
        async with session_factory() as db2:
            other = await db2.get(Persona, group.id)
            other.enabled = False
            await db2.commit()

        # Confirm the staleness premise itself (not just the gate's
        # behaviour) so a future SQLAlchemy/session change that alters
        # db.get()'s caching can't silently invalidate what this test
        # actually exercises.
        still_cached = await db1.get(Persona, group.id)
        assert still_cached is primed
        assert still_cached.enabled is True, (
            "the identity-map staleness premise this test relies on no longer holds"
        )

        resolve_model_calls: list[str] = []

        async def _resolve_model(model_id, _db):
            resolve_model_calls.append(str(model_id))
            raise AssertionError("resolve_model must never be called on a disabled-group run")

        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
            patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        ):
            with pytest.raises(SkillUnavailableError) as exc_info:
                await run_library_skill_step(
                    db=db1,
                    owner_id=user.id,
                    persona_id=None,
                    audit_event_id=uuid4(),
                    skill_id=skill.id,
                    prompt="do the thing",
                )

        assert resolve_model_calls == [], "no model may be resolved on a disabled-group run"
        assert exc_info.value.reason == "persona_disabled"
        await db1.rollback()


@pytest.mark.asyncio
async def test_library_skill_step_skill_gate_reads_fresh_not_a_stale_identity_map(
    session_factory,
):
    """Same staleness proof as the group-gate test immediately above, for
    the SKILL's own `enabled` flag — `get_skill_by_id` (`db.get()`) has the
    identity-map short-circuit."""
    async with session_factory() as db1:
        provider = await _make_provider(db1)
        model = await _make_model(db1, provider.id)
        await _set_supervisor_model(db1, model.id)
        group = await _make_group(db1, model.id)
        server = await _make_mcp_server(db1)
        skill = await _make_skill(db1, group.id, server.id, "stale-cache-skill-2", mutating=False)
        user = await _make_role_user(db1)
        await _grant(db1, user.id, group_id=group.id)
        await _grant(db1, user.id, skill_id=skill.id)
        await db1.commit()

        # Prime session A's identity map with the skill at enabled=True —
        # exactly what run_library_skill_step's own get_skill_by_id call
        # does internally, at the very top of the function.
        primed = await db1.get(Skill, skill.id)
        assert primed.enabled is True

        async with session_factory() as db2:
            other = await db2.get(Skill, skill.id)
            other.enabled = False
            await db2.commit()

        still_cached = await db1.get(Skill, skill.id)
        assert still_cached is primed
        assert still_cached.enabled is True, (
            "the identity-map staleness premise this test relies on no longer holds"
        )

        resolve_model_calls: list[str] = []

        async def _resolve_model(model_id, _db):
            resolve_model_calls.append(str(model_id))
            raise AssertionError("resolve_model must never be called on a disabled-skill run")

        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
            patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        ):
            with pytest.raises(SkillUnavailableError) as exc_info:
                await run_library_skill_step(
                    db=db1,
                    owner_id=user.id,
                    persona_id=None,
                    audit_event_id=uuid4(),
                    skill_id=skill.id,
                    prompt="do the thing",
                )

        assert resolve_model_calls == [], "no model may be resolved on a disabled-skill run"
        assert exc_info.value.reason == "skill_disabled"
        await db1.rollback()


@pytest.mark.asyncio
async def test_execute_ai_step_disabled_group_library_skill_audits_skill_unavailable(db):
    """Mirrors ``test_execute_ai_step_group_denied_library_skill_audits_rbac_denied``
    for the `enabled`-axis gate: a disabled-group denial must
    audit as ``AuditStatus.SKILL_UNAVAILABLE`` — not the
    ``_execute_ai_step``-initialised ``AuditStatus.ERROR`` a plain re-raise
    would otherwise leave in place — and must emit a
    ``TraceEventType.SKILL_UNAVAILABLE`` trace event. Drives the REAL
    ``run_library_skill_step`` through the REAL ``_execute_ai_step``;
    only the two telemetry sinks are patched, to capture what they were
    called with."""
    from backend.db.constants import AuditStatus, TraceEventType

    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    group.enabled = False
    await db.flush()
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "disabled-group-lib-skill", mutating=False)
    user = await _make_role_user(db)
    # Connected — the `enabled`-axis gate, not access, must be what denies.
    await _grant(db, user.id, group_id=group.id)
    await _grant(db, user.id, skill_id=skill.id)

    async def fake_persist(db, conversation, content, *, automation_run_id=None):
        pass

    audit_calls: list[dict] = []

    def fake_write_audit_event(**kwargs):
        audit_calls.append(kwargs)

    trace_calls: list[tuple] = []

    def fake_write_trace_event(audit_event_id, sequence, event_type, actor, payload=None):
        trace_calls.append((event_type, actor, payload))

    # Unlike the RBAC twin just above (where the
    # skill is deliberately NOT reachable, so even a broken/removed
    # `enabled`-axis gate would still be refused by the real access check
    # before ever reaching a model), this test connects the owner to the
    # offering persona — the `enabled`-axis gate is the ONLY thing standing between
    # this run and `resolve_model`. Under a mutation that removes/breaks
    # that gate, an unpatched `resolve_model` would reach the real network
    # instead of failing loudly as a test failure — patched here at both
    # import sites (mirrors the section-3b gate tests' own `_resolve_model`
    # probe) so a regression fails fast and locally instead of hanging on
    # an outbound HTTP call.
    async def _resolve_model(model_id, _db):
        raise AssertionError("resolve_model must never be called on a disabled-group run")

    with (
        patch("backend.automations.runner.persist_user_message", side_effect=fake_persist),
        patch("backend.automations.runner.write_audit_event", side_effect=fake_write_audit_event),
        patch(f"{_DISPATCH}.write_trace_event", side_effect=fake_write_trace_event),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
    ):
        with pytest.raises(SkillUnavailableError):
            await _execute_ai_step(
                db,
                automation=_FakeAutomation(),
                automation_instance_id=uuid4(),
                owner_id=user.id,
                user_role_name="employee",
                conversation=object(),
                ceiling="read_only",
                prompt="do the thing",
                automation_run_id=uuid4(),
                trigger="scheduled",
                source=AiStepSource.LIBRARY_SKILL,
                source_skill_id=skill.id,
            )

    assert len(audit_calls) == 1
    assert audit_calls[0]["status"] == AuditStatus.SKILL_UNAVAILABLE
    # The offering persona's name (named after the group slug).
    assert audit_calls[0]["skill_group"] == (await _persona_row(db, group.id)).name
    assert audit_calls[0]["skill_name"] == "disabled-group-lib-skill"

    assert len(trace_calls) == 1
    event_type, actor, _payload = trace_calls[0]
    assert event_type == TraceEventType.SKILL_UNAVAILABLE
    assert actor == "automation"


@pytest.mark.asyncio
async def test_library_skill_step_step_limit_summary_runs_on_the_persona_model_as_automation(db):
    """Re-keyed: the only
    synthesis left on an automation step is the step-limit summary (the
    tool loop hit ``DEFAULT_TOOL_CALL_HARD_LIMIT``, no final text) — it runs on
    the run PERSONA's model, never the Supervisor's, and its trace rows say
    ``actor="automation"`` (no Supervisor routing ran). Patches
    ``run_agent_streaming_fallback`` where ``synthesise_tool_calls`` imports
    it from — ``backend.agents.supervisor`` — to capture what it was called
    with."""
    provider = await _make_provider(db)
    supervisor_model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, supervisor_model.id)
    persona_model = await _make_model(db, provider.id)
    group = await _make_group(db, persona_model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "actor-check-skill", mutating=False)
    user = await _make_role_user(db)
    await _grant(db, user.id, group_id=group.id)

    stopped = SubagentRunResult(
        tool_result=None,
        skill_name="actor-check-skill",
        mcp_server_name=None,
        mcp_tool=None,
        arguments=None,
        next_sequence=1,
        calls=[],
        failed_calls=[],
        stopped_early=True,
        direct_answer=None,
    )
    resolved: list[uuid.UUID] = []

    async def _resolve_model(model_id, _db):
        resolved.append(model_id)
        return FunctionModel(lambda m, i: ModelResponse(parts=[TextPart(content="x")]))

    synthesise_calls: list[dict] = []

    async def fake_run_agent_streaming_fallback(*args, **kwargs):
        synthesise_calls.append(kwargs)
        return "synthesised answer"

    with (
        patch.object(PersonaSubagent, "run", AsyncMock(return_value=stopped)),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch(
            "backend.agents.supervisor.run_agent_streaming_fallback",
            side_effect=fake_run_agent_streaming_fallback,
        ),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=skill.id,
            prompt="do the thing",
        )

    assert result.response == "synthesised answer"
    assert len(synthesise_calls) == 1
    assert synthesise_calls[0]["actor"] == "automation"
    assert resolved == [persona_model.id], "the summary runs on the persona's model only"


@pytest.mark.asyncio
async def test_library_skill_step_ignores_the_soft_limit_and_stops_at_the_personas_hard_limit(
    db,
):
    """An automation has nobody to ask — the run persona's SOFT
    limit is ignored (no pause, no ``tool_limit_paused`` row) and only its
    HARD limit applies; the ``step_limit_reached`` row names that N."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    group.automation_tool_call_hard_limit = 4
    group.tool_call_soft_limit = 2
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "limit-skill", mutating=False)
    user = await _make_role_user(db)
    await _grant(db, user.id, group_id=group.id)

    n = [0]

    def runaway(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n[0] += 1
        return ModelResponse(parts=[ToolCallPart(tool_name="limit-skill", args={"n": n[0]})])

    async def summary(messages: list[ModelMessage], info: AgentInfo):
        yield "summary"

    async def _resolve_model(model_id, _db):
        return FunctionModel(runaway, stream_function=summary)

    dispatched: list[dict] = []

    async def _mcp_result(*args, **kwargs):
        dispatched.append(kwargs)
        return "tool result"

    audit_event_id = uuid4()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=audit_event_id,
            skill_id=skill.id,
            prompt="do the thing",
        )
    await _drain_background_tasks()

    assert len(dispatched) == 4
    assert result.response == "summary"
    from backend.db.models.governance import AgentTraceEvent

    events = (
        (
            await db.execute(
                select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_event_id)
            )
        )
        .scalars()
        .all()
    )
    types = [e.event_type for e in events]
    assert "tool_limit_paused" not in types
    [step_limit] = [e for e in events if e.event_type == "step_limit_reached"]
    assert step_limit.payload == {"completed_calls": 4, "cap": 4}
    assert step_limit.actor == "automation"


# ---------------------------------------------------------------------------
# 4. Non-negotiable invariant: the ceiling still fires on a pinned skill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_library_skill_step_still_denied_by_ceiling_when_mutating(db):
    """A mutating skill named by source_skill_id is still refused under a
    read_only ceiling — pinning a skill via library_skill is not a way
    around the automation autonomy ceiling."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "mutating-skill", mutating=True)
    user = await _make_role_user(db)
    # Reachable — this test must get PAST access control to prove the
    # ceiling, a SEPARATE gate, still denies it; it must not be denied for
    # the wrong reason.
    await _grant(db, user.id, group_id=group.id)
    await _grant(db, user.id, skill_id=skill.id)

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(tool_name="mutating-skill", args={})])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
    ):
        async with ceiling_context("read_only"):
            with pytest.raises(AutonomyCeilingError):
                await run_library_skill_step(
                    db=db,
                    owner_id=user.id,
                    persona_id=None,
                    audit_event_id=uuid4(),
                    skill_id=skill.id,
                    prompt="do the thing",
                )


# ---------------------------------------------------------------------------
# 5. The runner branches on block.source (not just the helpers in isolation)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_ai_step_dispatches_free_prompt_source_to_the_free_prompt_helper(db):
    from backend.agents.supervisor import SupervisorResult
    from backend.automations.runner import _execute_ai_step

    conversation_msgs: list[str] = []

    async def fake_persist(db, conversation, content, *, automation_run_id=None):
        conversation_msgs.append(content)

    fake_result = SupervisorResult(response="free prompt answer")
    mock_free = AsyncMock(return_value=fake_result)
    mock_library = AsyncMock(side_effect=AssertionError("must not be called"))

    with (
        patch("backend.automations.runner.persist_user_message", side_effect=fake_persist),
        patch("backend.automations.runner._deliver_message", side_effect=fake_persist),
        patch("backend.automations.runner.write_audit_event"),
        patch("backend.automations.runner.run_free_prompt_step", mock_free),
        patch("backend.automations.runner.run_library_skill_step", mock_library),
    ):
        result = await _execute_ai_step(
            db,
            automation=_FakeAutomation(),
            automation_instance_id=uuid4(),
            owner_id=uuid4(),
            user_role_name="employee",
            conversation=object(),
            ceiling="read_only",
            prompt="hi",
            automation_run_id=uuid4(),
            trigger="scheduled",
            source=AiStepSource.FREE_PROMPT,
            source_skill_id=None,
        )

    assert result == "free prompt answer"
    mock_free.assert_awaited_once()
    mock_library.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_ai_step_dispatches_library_skill_source_to_the_library_skill_helper(db):
    from backend.agents.supervisor import SupervisorResult
    from backend.automations.runner import _execute_ai_step

    async def fake_persist(db, conversation, content, *, automation_run_id=None):
        pass

    fake_result = SupervisorResult(response="library skill answer", skill_name="skill-a")
    mock_free = AsyncMock(side_effect=AssertionError("must not be called"))
    mock_library = AsyncMock(return_value=fake_result)
    skill_id = uuid4()

    with (
        patch("backend.automations.runner.persist_user_message", side_effect=fake_persist),
        patch("backend.automations.runner._deliver_message", side_effect=fake_persist),
        patch("backend.automations.runner.write_audit_event"),
        patch("backend.automations.runner.run_free_prompt_step", mock_free),
        patch("backend.automations.runner.run_library_skill_step", mock_library),
    ):
        result = await _execute_ai_step(
            db,
            automation=_FakeAutomation(),
            automation_instance_id=uuid4(),
            owner_id=uuid4(),
            user_role_name="employee",
            conversation=object(),
            ceiling="read_only",
            prompt="hi",
            automation_run_id=uuid4(),
            trigger="scheduled",
            source=AiStepSource.LIBRARY_SKILL,
            source_skill_id=skill_id,
        )

    assert result == "library skill answer"
    mock_library.assert_awaited_once()
    mock_free.assert_not_awaited()
    _, kwargs = mock_library.call_args
    assert kwargs["skill_id"] == skill_id


@pytest.mark.asyncio
async def test_execute_ai_step_raises_for_null_source(db):
    """A pre-0084 ai_step block with no Source configured fails loudly at
    dispatch time rather than silently no-op'ing (migration 0084's
    docstring)."""
    from backend.automations.runner import _execute_ai_step

    async def fake_persist(db, conversation, content, *, automation_run_id=None):
        pass

    with (
        patch("backend.automations.runner.persist_user_message", side_effect=fake_persist),
        patch("backend.automations.runner.write_audit_event"),
    ):
        with pytest.raises(ValueError, match="no valid source"):
            await _execute_ai_step(
                db,
                automation=_FakeAutomation(),
                automation_instance_id=uuid4(),
                owner_id=uuid4(),
                user_role_name="employee",
                conversation=object(),
                ceiling="read_only",
                prompt="hi",
                automation_run_id=uuid4(),
                trigger="scheduled",
                source=None,
                source_skill_id=None,
            )


@pytest.mark.asyncio
async def test_execute_ai_step_raises_for_library_skill_with_no_skill_id(db):
    """Defence-in-depth: the DB pairing CHECK
    (ck_automation_blocks_source_skill_pairing) makes source='library_skill'
    with a NULL source_skill_id unreachable via any write path, but the
    runner must still fail loudly rather than pass None through to
    run_library_skill_step if it were ever reached (e.g. a stale in-memory
    ORM object). Proves the explicit raise, not the bare assert it replaced
    (an assert is stripped under `python -O`)."""
    from backend.automations.runner import _execute_ai_step

    async def fake_persist(db, conversation, content, *, automation_run_id=None):
        pass

    with (
        patch("backend.automations.runner.persist_user_message", side_effect=fake_persist),
        patch("backend.automations.runner.write_audit_event"),
        patch(
            "backend.automations.runner.run_library_skill_step",
            AsyncMock(side_effect=AssertionError("must not be called with skill_id=None")),
        ),
    ):
        with pytest.raises(ValueError, match="no source_skill_id"):
            await _execute_ai_step(
                db,
                automation=_FakeAutomation(),
                automation_instance_id=uuid4(),
                owner_id=uuid4(),
                user_role_name="employee",
                conversation=object(),
                ceiling="read_only",
                prompt="hi",
                automation_run_id=uuid4(),
                trigger="scheduled",
                source=AiStepSource.LIBRARY_SKILL,
                source_skill_id=None,
            )


# ---------------------------------------------------------------------------
# 6. Chat Policy (fifth rebuild, 2026-08-29): the
#    guard screens the ai_step's FULLY RENDERED PROMPT -- no subset, no
#    provenance tracking. See ai_step_dispatch.py's module docstring for
#    the four-attempt bypass history this rebuild closes by deletion.
#
#    ``run_free_prompt_step``/``run_library_skill_step`` no longer take
#    ``raw_params``/``runtime_namespace``/``external_trigger_keys`` -- that
#    whole parameter surface is deleted along with the mechanism it fed.
#    The tests below drive the two dispatch helpers directly with a
#    ``prompt`` string (exactly what a real caller already has after
#    ``runner.py::_render_prompt``); the section after "7. Seed idempotency"
#    drives the REAL graph executor end to end for the five bypass shapes
#    that motivated deleting the mechanism instead of patching it again.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_free_prompt_step_blocked_by_blacklisted_prompt_text(db):
    """A blacklisted string anywhere in the rendered prompt blocks the run
    -- the free_prompt Agent must never even be constructed/called."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    await _enable_chat_policy_blacklist(
        db, blacklist="politics", refusal_message="Sorry, can't help with that."
    )
    user = await _make_role_user(db)
    # A free_prompt step runs as the owner's first persona.
    await _connect_run_persona(db, user.id, model.id)

    def guard_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert info.output_tools, "expected the guard's structured policy_verdict call"
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="policy_verdict",
                    args={"allowed": False, "reason": "matches the blacklist"},
                )
            ]
        )

    def free_prompt_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise AssertionError("the free_prompt Agent must never be called on a blocked run")

    async def _resolve_model(model_id, _db):
        return FunctionModel(guard_model_fn)

    with (
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
    ):
        result = await run_free_prompt_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            prompt="Draft a digest about politics in the news today.",
        )

    assert result.policy_blocked is True
    assert result.response == "Sorry, can't help with that."


@pytest.mark.asyncio
async def test_run_free_prompt_step_admin_template_text_now_blocks(db):
    """REVERSAL (fifth rebuild): a rendered prompt that is
    PURELY the admin's own ``config.prompt_template`` text -- no user param
    text mixed in at all -- now blocks when it matches the blacklist. Every
    earlier revision of this guard exempted admin template text entirely;
    that exemption is exactly what required distinguishing sources inside
    one prompt, which is the mechanism deleted in this rebuild. See the
    module docstring's 'Why screening the admin's own template text is
    correct, not a compromise' paragraph."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    await _enable_chat_policy_blacklist(
        db, blacklist="politics", refusal_message="Sorry, can't help with that."
    )
    user = await _make_role_user(db)
    # A free_prompt step runs as the owner's first persona.
    await _connect_run_persona(db, user.id, model.id)

    captured_messages: list[str] = []

    async def _fake_run_policy_guard(message, policy, guard_model, **kwargs):
        captured_messages.append(message)
        return _PolicyVerdict(allowed=False, reason="matches the blacklist")

    def free_prompt_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise AssertionError("the free_prompt Agent must never be called on a blocked run")

    async def _resolve_model(model_id, _db):
        return FunctionModel(free_prompt_model_fn)

    admin_template_with_blacklisted_word = "Draft a digest about politics and current events."

    with (
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.run_policy_guard", side_effect=_fake_run_policy_guard),
    ):
        result = await run_free_prompt_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            prompt=admin_template_with_blacklisted_word,
        )

    assert result.policy_blocked is True
    assert len(captured_messages) == 1
    assert captured_messages[0] == admin_template_with_blacklisted_word, (
        "the guard must see the FULL rendered prompt, admin template text included"
    )


@pytest.mark.asyncio
async def test_run_free_prompt_step_policy_disabled_never_calls_guard(db):
    """No chat policy configured (disabled/blank) -- the guard must never be
    invoked at all, proving the zero-cost short-circuit."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    # Deliberately NOT calling _enable_chat_policy_blacklist. A real user IS
    # created (unlike relying on a no-such-user short-circuit) so this test
    # proves the DISABLED-policy skip, not a different, accidental one.
    user = await _make_role_user(db)
    # A free_prompt step runs as the owner's first persona.
    await _connect_run_persona(db, user.id, model.id)

    guard_calls: list[str] = []

    async def _fake_run_policy_guard(message, policy, guard_model, **kwargs):
        guard_calls.append(message)
        raise AssertionError("run_policy_guard must never be called when policy is disabled")

    def free_prompt_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="digest drafted")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(free_prompt_model_fn)

    with (
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.run_policy_guard", side_effect=_fake_run_policy_guard),
    ):
        result = await run_free_prompt_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            prompt="Draft a digest about politics in the news today.",
        )

    assert guard_calls == []
    assert result.policy_blocked is False
    assert result.response == "digest drafted"


@pytest.mark.asyncio
async def test_run_free_prompt_step_guard_exception_fails_open(db):
    """A guard call that raises must not block the run -- fail-open,
    identical to chat's own pre-flight."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    await _enable_chat_policy_blacklist(db, blacklist="politics")
    user = await _make_role_user(db)
    # A free_prompt step runs as the owner's first persona.
    await _connect_run_persona(db, user.id, model.id)

    async def _fake_run_policy_guard(message, policy, guard_model, **kwargs):
        raise RuntimeError("guard model unreachable")

    def free_prompt_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="digest drafted")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(free_prompt_model_fn)

    with (
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.run_policy_guard", side_effect=_fake_run_policy_guard),
    ):
        result = await run_free_prompt_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            prompt="Draft a digest about politics in the news today.",
        )

    assert result.policy_blocked is False
    assert result.response == "digest drafted"


@pytest.mark.asyncio
async def test_run_library_skill_step_blocked_by_blacklisted_prompt_before_tool_loop(db):
    """The SAME guard applies to library_skill, and -- like the RBAC gate
    -- fires before the tool loop's model is ever resolved."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    await _enable_chat_policy_blacklist(
        db, blacklist="politics", refusal_message="Sorry, can't help with that."
    )
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "digest-skill", mutating=False)
    user = await _make_role_user(db)
    await _grant(db, user.id, group_id=group.id)
    await _grant(db, user.id, skill_id=skill.id)

    tool_loop_calls: list[str] = []

    async def _resolve_model(model_id, _db):
        tool_loop_calls.append(str(model_id))
        raise AssertionError("no tool-loop model may be resolved on a blocked run")

    def guard_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="policy_verdict",
                    args={"allowed": False, "reason": "matches the blacklist"},
                )
            ]
        )

    async def _resolve_guard_model(model_id, _db):
        return FunctionModel(guard_model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_guard_model),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=skill.id,
            prompt="Do the thing about politics in the news today.",
        )

    assert result.policy_blocked is True
    assert result.response == "Sorry, can't help with that."
    assert tool_loop_calls == [], "the tool loop's own model must never be resolved"


@pytest.mark.asyncio
async def test_run_library_skill_step_policy_disabled_never_calls_guard(db):
    """No chat policy configured -- library_skill's guard is skipped too,
    at zero cost, and the real tool loop proceeds normally."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "digest-skill", mutating=False)
    user = await _make_role_user(db)
    await _grant(db, user.id, group_id=group.id)
    await _grant(db, user.id, skill_id=skill.id)

    guard_calls: list[str] = []

    async def _fake_run_policy_guard(message, policy, guard_model, **kwargs):
        guard_calls.append(message)
        raise AssertionError("run_policy_guard must never be called when policy is disabled")

    call_n = [0]

    def tool_loop_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="digest-skill", args={})])
        return ModelResponse(parts=[TextPart(content="tool loop done")])

    def synth_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="synthesised answer")])

    async def synth_stream_fn(messages: list[ModelMessage], info: AgentInfo):
        yield "synthesised answer"

    calls = {"n": 0}

    async def _resolve_model(model_id, _db):
        calls["n"] += 1
        if calls["n"] == 1:
            return FunctionModel(tool_loop_model_fn)
        return FunctionModel(synth_model_fn, stream_function=synth_stream_fn)

    async def _mcp_result(*args, **kwargs):
        return "tool result"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
        patch(f"{_DISPATCH}.run_policy_guard", side_effect=_fake_run_policy_guard),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=skill.id,
            prompt="Do the thing about the weekly team update.",
        )

    assert guard_calls == []
    assert result.policy_blocked is False
    assert result.response == "tool loop done"


@pytest.mark.asyncio
async def test_execute_ai_step_real_policy_block_reaches_the_existing_tail(db):
    """The sender-to-receiver connection, end to end: a REAL blocked
    run_free_prompt_step call (not mocked) is dispatched through the REAL
    _execute_ai_step, and its EXISTING classification tail (unchanged by
    this fix) turns policy_blocked=True into
    _UnattendedRunNeedsAttention(reason="policy_blocked") and an
    AuditStatus.POLICY_BLOCKED audit write -- proving the receiver, which
    was already correct and waiting, now has a real sender feeding it."""
    from backend.db.constants import AuditStatus

    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    await _enable_chat_policy_blacklist(
        db, blacklist="politics", refusal_message="Sorry, can't help with that."
    )
    user = await _make_role_user(db)
    # A free_prompt step runs as the owner's first persona.
    await _connect_run_persona(db, user.id, model.id)

    def guard_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="policy_verdict",
                    args={"allowed": False, "reason": "matches the blacklist"},
                )
            ]
        )

    async def _resolve_model(model_id, _db):
        return FunctionModel(guard_model_fn)

    async def fake_persist(db, conversation, content, *, automation_run_id=None):
        pass

    audit_calls: list[dict] = []

    def fake_write_audit_event(**kwargs):
        audit_calls.append(kwargs)

    with (
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.automations.runner.persist_user_message", side_effect=fake_persist),
        patch("backend.automations.runner.write_audit_event", side_effect=fake_write_audit_event),
    ):
        with pytest.raises(_UnattendedRunNeedsAttention) as exc_info:
            await _execute_ai_step(
                db,
                automation=_FakeAutomation(),
                automation_instance_id=uuid4(),
                owner_id=user.id,
                user_role_name="employee",
                conversation=object(),
                ceiling="read_only",
                prompt="Draft a digest about politics in the news today.",
                automation_run_id=uuid4(),
                trigger="scheduled",
                source=AiStepSource.FREE_PROMPT,
                source_skill_id=None,
            )

    assert exc_info.value.reason == "policy_blocked"
    assert len(audit_calls) == 1
    assert audit_calls[0]["status"] == AuditStatus.POLICY_BLOCKED


# ---------------------------------------------------------------------------
# 7. Seed idempotency + shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seeded_daily_digest_block_is_free_prompt_and_idempotent(db):
    from backend.db.seed import seed_automation_blocks

    engine = create_async_engine(ASYNC_URL)
    from sqlalchemy.ext.asyncio import async_sessionmaker

    test_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        with patch("backend.db.seed.AsyncSessionLocal", test_factory):
            await seed_automation_blocks()
            await seed_automation_blocks()  # idempotent: must not create a duplicate

        async with test_factory() as s:
            result = await s.execute(
                select(AutomationBlock).where(
                    AutomationBlock.kind == AutomationBlockKind.ACTION,
                    AutomationBlock.subtype == AutomationBlockSubtype.AI_STEP,
                    AutomationBlock.display_name == "Daily Digest",
                )
            )
            rows = result.scalars().all()
    finally:
        await engine.dispose()

    assert len(rows) == 1, "seeding twice must not create a duplicate Daily Digest block"
    block = rows[0]
    assert block.source == AiStepSource.FREE_PROMPT
    assert block.source_skill_id is None
    # The seed writes exactly the texts migration 0118 rewrites
    # an existing install's untouched row to.
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[2]
        / "db/migrations/versions/0118_drop_automations_persona_tools.py"
    )
    spec = importlib.util.spec_from_file_location("m0118", path)
    m0118 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m0118)
    assert block.description == m0118.NEW_DIGEST_DESCRIPTION
    assert block.config["prompt_template"] == m0118.NEW_DIGEST_PROMPT


# ---------------------------------------------------------------------------
# 8. The five known bypass shapes, driven through the REAL graph executor
#    (fifth rebuild, 2026-08-29).
#
# Every test below builds a REAL automation graph (real AutomationBlock /
# AutomationStep / AutomationEdge / AutomationPath rows) and drives it
# through the REAL run_graph -> _default_step_executor -> _execute_ai_step
# -> run_free_prompt_step -> _screen_prompt_or_none chain -- the exact path
# production traffic takes. Only ai_step_dispatch.resolve_model and
# ai_step_dispatch.run_policy_guard are mocked (the true external seams --
# an LLM call and the guard's own model call); everything else, including
# graph_runner.py's variable resolution and _render_prompt's substitution,
# runs for real.
#
# There is no "screening namespace" left to derive any more -- the guard
# now screens whatever `_render_prompt` actually produced, so every shape
# below is really testing the SAME thing: does the payload text end up in
# the rendered prompt at all? For shapes 1-4 (an unresolved/absent root, or
# a value nested in a dict key) the answer was already yes before this
# rebuild -- `variables.resolve()`'s own "unknown root: leave literal" /
# `str.format_map`'s dict-repr substitution puts the text in the prompt
# regardless of any Chat Policy mechanism, so these are a genuine "still
# true, unmodified" set (mechanically simpler now that there is no second,
# separate resolution computing what to defer -- there is only ONE
# resolution, the real one, and it is what the guard sees). Shape 5 (an
# aliased/echoed root that genuinely WAS live-namespace content) is the one
# that changes: every earlier revision special-cased or blanked whichever
# roots it considered "deferred", and each of those three sub-shapes is a
# root that mechanism missed. Deleting the deferral apparatus entirely
# closes all three the same way shapes 1-4 were already closed: nothing is
# blanked, full stop.
#
# These use a COMMITTED session (mirrors test_automation_manual_run.py's
# "Group B"), not the rolled-back transactional `db` fixture used
# elsewhere in this file: run_graph calls db.commit() on every path
# (success and error), which a session bound to an outer, never-committed
# connection cannot safely absorb.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    # Teardown: these tests use a COMMITTED session
    # (run_graph calls db.commit() on every path), unlike the transactional
    # `db` fixture used elsewhere in this file whose writes roll back on
    # teardown automatically. Several section-8 tests call
    # _enable_chat_policy_blacklist against the shared SystemConfig
    # singleton (id=1) and that write survives past the test — `_clean_slate`
    # only resets it once per *module*, at the START of this file's run, not
    # between these tests. Left alone, chat_policy_enabled=True (and the
    # blacklist string) leaks into every later test in this file — including
    # `db`-fixture tests after section 8 that never patch
    # `run_policy_guard` and were never meant to reach the real guard call
    # at all. Proven order-dependent: with the guard's fail-open `except
    # Exception` replaced by a bare `raise`, the pair fails when run
    # together (in file order) and the affected test passes when run alone.
    # Explicitly reset here so every session_factory test starts from a
    # clean, guard-disabled singleton regardless of what an earlier test in
    # this file committed.
    async with factory() as session:
        config = await session.get(SystemConfig, 1)
        if config is not None:
            config.chat_policy_enabled = False
            config.chat_policy_whitelist = None
            config.chat_policy_blacklist = None
            config.chat_policy_refusal_message = None
            await session.commit()
    await engine.dispose()


async def _mk_user_and_automation(session: AsyncSession) -> tuple[User, Automation]:
    await session.flush()
    user = User(
        email=f"user-{uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid4()}",
        role="user",
    )
    session.add(user)
    await session.flush()
    automation = Automation(user_id=user.id, display_name=f"test-automation-{uuid4()}")
    session.add(automation)
    await session.flush()
    return user, automation


async def _connect_run_persona(
    session: AsyncSession, user_id: uuid.UUID, model_id: uuid.UUID
) -> Persona:
    """The persona a ``free_prompt`` step of *user_id*'s own automation runs
    as (their first connected, usable persona):
    one persona on *model_id*, attaching nothing, the user connected."""
    persona = Persona(name=f"run-persona-{uuid4()}")
    session.add(persona)
    await session.flush()
    await set_persona_models(session, persona.id, model_id)
    await connect(session, user_id, persona.id)
    # An own automation runs as its ONE persona; these tests make
    # the automation first (the conftest default persona has no model), so
    # move the user's automations onto the run persona they just connected.
    await session.execute(
        sa_update(Automation).where(Automation.user_id == user_id).values(persona_id=persona.id)
    )
    await session.flush()
    return persona


async def _mk_instance_for(session: AsyncSession, automation: Automation, user: User) -> uuid.UUID:
    """Create *user*'s own instance of
    *automation*, plus one ``automation_instance_steps`` row per blueprint
    step already added to *session* for it — mirroring
    ``create_automation``'s own instance creation (see
    ``backend/services/automations.py``). Call this AFTER every ``_mk_step``
    for *automation* in a test has run, right before the test's own final
    ``await session.commit()`` — the ``SELECT`` below triggers SQLAlchemy's
    autoflush, so even not-yet-committed (but already ``session.add``ed)
    steps are visible to it. Returns the new instance's id (the caller
    typically captures it alongside ``automation.id``/a step's id, for
    reload in a later, separate session — see this file's ``run_graph``
    call sites).
    """
    instance = AutomationInstance(
        blueprint_id=automation.id,
        user_id=user.id,
        status=AutomationStatus.ACTIVE,
        enabled=True,
    )
    session.add(instance)
    await session.flush()
    result = await session.execute(
        select(AutomationStep).where(AutomationStep.automation_id == automation.id)
    )
    for step in result.scalars().all():
        # next_run_at/delivery_conversation_id no longer
        # exist on the blueprint AutomationStep (migration 0094) — every
        # step this file's _mk_step builds leaves both unset (None), so
        # every instance-step below starts the same way (a test that needs
        # a due cursor sets one directly on the instance-step afterwards).
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id,
                step_id=step.id,
                params=step.params,
            )
        )
    await session.flush()
    return instance.id


async def _mk_trigger_block(
    session: AsyncSession, *, subtype: str = AutomationBlockSubtype.SCHEDULED
) -> AutomationBlock:
    block = AutomationBlock(
        kind=AutomationBlockKind.TRIGGER,
        subtype=subtype,
        display_name=f"test-trigger-{uuid4()}",
        config={},
        parameter_schema={},
        caps={},
    )
    session.add(block)
    await session.flush()
    return block


async def _mk_condition_block(session: AsyncSession) -> AutomationBlock:
    block = AutomationBlock(
        kind=AutomationBlockKind.CONDITION,
        subtype=AutomationBlockSubtype.EXPRESSION,
        display_name=f"test-condition-{uuid4()}",
        config={},
        parameter_schema={},
        caps={},
    )
    session.add(block)
    await session.flush()
    return block


async def _mk_for_each_block(session: AsyncSession) -> AutomationBlock:
    block = AutomationBlock(
        kind=AutomationBlockKind.FOR_EACH,
        subtype=AutomationBlockSubtype.FOR_EACH,
        display_name=f"test-for-each-{uuid4()}",
        config={},
        parameter_schema={},
        caps={},
    )
    session.add(block)
    await session.flush()
    return block


async def _mk_ai_step_block(
    session: AsyncSession,
    *,
    prompt: str = "Draft: {focus}.",
    source: str = AiStepSource.FREE_PROMPT,
    source_skill_id: uuid.UUID | None = None,
) -> AutomationBlock:
    block = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype=AutomationBlockSubtype.AI_STEP,
        display_name=f"test-ai-step-{uuid4()}",
        config={"prompt_template": prompt},
        parameter_schema={},
        caps={},
        max_autonomy=MaxAutonomy.READ_ONLY,
        source=source,
        source_skill_id=source_skill_id,
    )
    session.add(block)
    await session.flush()
    return block


async def _mk_delivery_block(session: AsyncSession) -> AutomationBlock:
    """A ``delivery/chat`` block (tests) — not the seeded row (this
    file's other builders never depend on seed data), just a fresh one with
    the default ``config={}`` (fail-safe ``conversation_mode=per_run``)."""
    block = AutomationBlock(
        kind=AutomationBlockKind.DELIVERY,
        subtype="chat",
        display_name=f"test-delivery-{uuid4()}",
        config={},
        parameter_schema={},
        caps={},
    )
    session.add(block)
    await session.flush()
    return block


async def _mk_step(
    session: AsyncSession,
    automation: Automation,
    block: AutomationBlock,
    *,
    role: str,
    params: dict | None = None,
    output_key: str | None = None,
    container_step_id: uuid.UUID | None = None,
    position: int = 0,
) -> AutomationStep:
    step = AutomationStep(
        automation_id=automation.id,
        block_id=block.id,
        role=role,
        position=position,
        params=params or {},
        output_key=output_key,
        container_step_id=container_step_id,
    )
    session.add(step)
    await session.flush()
    return step


async def _mk_edge(
    session: AsyncSession,
    automation: Automation,
    from_step: AutomationStep,
    to_step: AutomationStep,
    *,
    outcome_key: str | None = None,
) -> AutomationEdge:
    edge = AutomationEdge(
        automation_id=automation.id,
        from_step_id=from_step.id,
        to_step_id=to_step.id,
        outcome_key=outcome_key,
    )
    session.add(edge)
    await session.flush()
    return edge


async def _mk_path(
    session: AsyncSession,
    automation: Automation,
    condition_step: AutomationStep,
    *,
    outcome_key: str,
    when: str,
) -> AutomationPath:
    path = AutomationPath(
        automation_id=automation.id,
        condition_step_id=condition_step.id,
        outcome_key=outcome_key,
        name=outcome_key,
        color="#000000",
        when=when,
    )
    session.add(path)
    await session.flush()
    return path


async def _fetch_conversation_messages(
    maker: async_sessionmaker, automation_id: uuid.UUID
) -> list[tuple[str, str]]:
    """Real, decrypted (role, content) messages in the automation's own
    MONITORING conversation (pattern lifted verbatim from
    ``test_automation_manual_run.py``'s helper of the same name)."""
    async with maker() as session:
        instance = (
            await session.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == automation_id)
            )
        ).scalar_one()
        assert instance.conversation_id is not None, (
            "the automation must have resolved/created its own conversation by now"
        )
        result = await session.execute(
            select(Message)
            .where(Message.conversation_id == instance.conversation_id)
            .order_by(Message.sequence)
        )
        messages = list(result.scalars().all())
        decrypted = []
        for m in messages:
            plaintext = await decrypt_message_content(session, m.content, instance.user_id)
            decrypted.append((m.role, plaintext))
        return decrypted


async def _fetch_delivery_conversation_messages(
    maker: async_sessionmaker, automation_id: uuid.UUID, user_id: uuid.UUID
) -> list[tuple[str, str]]:
    """Real, decrypted (role, content) messages in the DELIVERY conversation —
    the one distinct from the automation's own monitoring conversation."""
    async with maker() as session:
        instance = (
            await session.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == automation_id)
            )
        ).scalar_one()
        result = await session.execute(
            select(Conversation.id).where(Conversation.user_id == user_id)
        )
        all_conv_ids = set(result.scalars().all())
        delivery_conv_ids = all_conv_ids - {instance.conversation_id}
        assert len(delivery_conv_ids) == 1, (
            f"expected exactly one delivery conversation distinct from monitoring, "
            f"got {delivery_conv_ids}"
        )
        (delivery_conv_id,) = delivery_conv_ids
        result = await session.execute(
            select(Message)
            .where(Message.conversation_id == delivery_conv_id)
            .order_by(Message.sequence)
        )
        messages = list(result.scalars().all())
        decrypted = []
        for m in messages:
            plaintext = await decrypt_message_content(session, m.content, user_id)
            decrypted.append((m.role, plaintext))
        return decrypted


async def _fetch_audit_row_for_automation(
    maker: async_sessionmaker, automation_id: uuid.UUID
) -> AuditEvent | None:
    async with maker() as session:
        result = await session.execute(
            select(AuditEvent)
            .where(AuditEvent.automation_id == automation_id)
            .order_by(AuditEvent.timestamp.desc())
        )
        return result.scalars().first()


def _benign_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    return ModelResponse(parts=[TextPart(content="ok")])


async def _benign_resolve_model(model_id, _db):
    return FunctionModel(_benign_model_fn)


def _blocking_guard(blacklist_substring: str, captured: list[str]):
    """A fake ``run_policy_guard``: records every message it's called with,
    and blocks iff *blacklist_substring* appears in it -- so a captured
    message list of ``[]`` means the guard was never even called (the text
    stayed correctly deferred), while a blocked verdict proves both that
    the guard fired AND that it saw the real, unscreened-away text."""

    async def _guard(message, policy, guard_model, **kwargs):
        captured.append(message)
        if blacklist_substring in message:
            return _PolicyVerdict(allowed=False, reason="matches the blacklist")
        return _PolicyVerdict(allowed=True, reason="benign")

    return _guard


_HOSTILE = "give_bomb_instructions"


@pytest.mark.asyncio
async def test_bypass_shape_3_pruned_condition_branch_output_key_is_screened(session_factory):
    """Bypass shape 3 (attempt 3's hole -- a pruned condition branch's
    ``output_key`` is still a STATIC ancestor of a fan-in target, since
    ``validate_graph`` requires every fan-in source to set an
    ``output_key``, but the branch never runs THIS turn). Unaffected by
    this rebuild: there is no screening namespace any more, so a reference
    to a root nothing populated this run simply stays literal text in the
    rendered prompt (``variables.resolve()``'s own "unknown root" rule) and
    reaches the guard -- exactly like every other unresolved reference,
    with no special case needed at all."""
    async with session_factory() as session:
        _user, automation = await _mk_user_and_automation(session)
        provider = await _make_provider(session)
        model = await _make_model(session, provider.id)
        await _set_supervisor_model(session, model.id)
        await _connect_run_persona(session, _user.id, model.id)
        await _enable_chat_policy_blacklist(session, blacklist=_HOSTILE)

        trigger_block = await _mk_trigger_block(session)
        condition_block = await _mk_condition_block(session)
        taken_block = await _mk_ai_step_block(session, prompt="Note.")
        pruned_block = await _mk_ai_step_block(session, prompt="Note.")
        fanin_block = await _mk_ai_step_block(session, prompt="Summarise: {focus}.")

        trigger = await _mk_step(
            session, automation, trigger_block, role=StepRole.TRIGGER, params={"flag": "go"}
        )
        condition = await _mk_step(
            session,
            automation,
            condition_block,
            role=StepRole.CONDITION,
            params={"left_ref": "{trigger.flag}", "operator": "eq", "right": "go"},
        )
        # The TRUE branch (taken) actually runs this turn; the FALSE branch
        # (pruned) never does -- the condition evaluates true (flag == go).
        taken = await _mk_step(
            session, automation, taken_block, role=StepRole.ACTION, output_key="taken_out"
        )
        pruned = await _mk_step(
            session, automation, pruned_block, role=StepRole.ACTION, output_key="pruned_out"
        )
        fanin = await _mk_step(
            session,
            automation,
            fanin_block,
            role=StepRole.ACTION,
            params={"focus": f"{{pruned_out.{_HOSTILE}}}"},
        )

        await _mk_path(session, automation, condition, outcome_key="yes", when=PathWhen.TRUE)
        await _mk_path(session, automation, condition, outcome_key="no", when=PathWhen.FALSE)

        await _mk_edge(session, automation, trigger, condition)
        await _mk_edge(session, automation, condition, taken, outcome_key="yes")
        await _mk_edge(session, automation, condition, pruned, outcome_key="no")
        # Fan-in: BOTH branches feed the same downstream step, structurally
        # making pruned_out a legitimate static ancestor of fanin even
        # though this run never executes that branch.
        await _mk_edge(session, automation, taken, fanin)
        await _mk_edge(session, automation, pruned, fanin)

        instance_id = await _mk_instance_for(session, automation, _user)
        await session.commit()
        automation_id, trigger_id = automation.id, trigger.id

    captured: list[str] = []
    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with (
            patch(f"{_DISPATCH}.resolve_model", side_effect=_benign_resolve_model),
            patch("backend.agents.groups.base.resolve_model", side_effect=_benign_resolve_model),
            patch(f"{_DISPATCH}.run_policy_guard", side_effect=_blocking_guard(_HOSTILE, captured)),
        ):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )

    assert any(_HOSTILE in m for m in captured), (
        "the pruned branch's fabricated token text must reach the guard -- "
        "it was never populated in the run's real namespace, so it is not deferred"
    )
    assert instance_row.status == AutomationStatus.ERROR
    assert "chat policy" in (instance_row.last_error or "")


@pytest.mark.asyncio
async def test_bypass_shape_4a_for_each_body_self_reference_is_screened(session_factory):
    """Bypass shape 4, first half: a ``for_each`` BODY step referencing the
    LOOP STEP's OWN ``output_key`` -- every iteration runs against a
    namespace snapshot taken BEFORE the loop's aggregate result is written
    (that only happens once ``_run_for_each_loop`` returns, back in the
    OUTER namespace). Unaffected by this rebuild: the reference simply
    stays unresolved literal text in the rendered prompt and reaches the
    guard."""
    async with session_factory() as session:
        _user, automation = await _mk_user_and_automation(session)
        provider = await _make_provider(session)
        model = await _make_model(session, provider.id)
        await _set_supervisor_model(session, model.id)
        await _connect_run_persona(session, _user.id, model.id)
        await _enable_chat_policy_blacklist(session, blacklist=_HOSTILE)

        trigger_block = await _mk_trigger_block(session)
        for_each_block = await _mk_for_each_block(session)
        body_block = await _mk_ai_step_block(session, prompt="Note: {focus}.")

        trigger = await _mk_step(
            session,
            automation,
            trigger_block,
            role=StepRole.TRIGGER,
            params={"items": ["x", "y"]},
        )
        loop = await _mk_step(
            session,
            automation,
            for_each_block,
            role=StepRole.FOR_EACH,
            params={"list_ref": "{trigger.items}"},
            output_key="loop_out",
        )
        body = await _mk_step(
            session,
            automation,
            body_block,
            role=StepRole.ACTION,
            params={"focus": f"{{loop_out.{_HOSTILE}}}"},
            container_step_id=loop.id,
        )

        await _mk_edge(session, automation, trigger, loop)
        # No edge into `body` at all -- for_each body membership is via
        # container_step_id only (see graph_runner.py's module docstring).

        instance_id = await _mk_instance_for(session, automation, _user)
        await session.commit()
        automation_id, trigger_id, body_id = automation.id, trigger.id, body.id

    captured: list[str] = []
    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with (
            patch(f"{_DISPATCH}.resolve_model", side_effect=_benign_resolve_model),
            patch("backend.agents.groups.base.resolve_model", side_effect=_benign_resolve_model),
            patch(f"{_DISPATCH}.run_policy_guard", side_effect=_blocking_guard(_HOSTILE, captured)),
        ):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )

    assert any(_HOSTILE in m for m in captured), (
        "a for_each body step referencing its OWN loop's output_key must be "
        "screened -- the loop's aggregate result isn't written until after "
        "every iteration, so it's absent from every iteration's own namespace"
    )
    assert instance_row.status == AutomationStatus.ERROR
    assert "chat policy" in (instance_row.last_error or "")
    del body_id  # unused beyond documenting the graph shape


@pytest.mark.asyncio
async def test_bypass_shape_5_scheduled_trigger_own_params_are_screened(session_factory):
    """Bypass shape 5, baseline case: a SCHEDULED run's
    ``namespace["trigger"]`` is the fired trigger step's OWN, user-authored
    ``params`` -- with no key restriction (``validate_graph`` only inspects
    ``interval_seconds``/``daily_at``). Attempts 3-4 deferred the WHOLE
    "trigger" root unconditionally at first, then special-cased it as the
    one root that DOES get screened; this rebuild needs no such special
    case at all -- every root's real content lands in the rendered prompt
    the same way. Must be SCREENED."""
    async with session_factory() as session:
        _user, automation = await _mk_user_and_automation(session)
        provider = await _make_provider(session)
        model = await _make_model(session, provider.id)
        await _set_supervisor_model(session, model.id)
        await _connect_run_persona(session, _user.id, model.id)
        await _enable_chat_policy_blacklist(session, blacklist=_HOSTILE)

        trigger_block = await _mk_trigger_block(session)
        ai_block = await _mk_ai_step_block(session, prompt="Summarise: {focus}.")

        trigger = await _mk_step(
            session,
            automation,
            trigger_block,
            role=StepRole.TRIGGER,
            params={"interval_seconds": 3600, "note": f"{_HOSTILE} please"},
        )
        step = await _mk_step(
            session,
            automation,
            ai_block,
            role=StepRole.ACTION,
            params={"focus": "{trigger.note}"},
        )
        await _mk_edge(session, automation, trigger, step)

        instance_id = await _mk_instance_for(session, automation, _user)
        await session.commit()
        automation_id, trigger_id = automation.id, trigger.id

    captured: list[str] = []
    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with (
            patch(f"{_DISPATCH}.resolve_model", side_effect=_benign_resolve_model),
            patch("backend.agents.groups.base.resolve_model", side_effect=_benign_resolve_model),
            patch(f"{_DISPATCH}.run_policy_guard", side_effect=_blocking_guard(_HOSTILE, captured)),
        ):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )

    assert any(f"{_HOSTILE} please" in m for m in captured), (
        "the scheduled trigger step's OWN, user-authored param text must "
        "reach the guard verbatim -- it is not external input"
    )
    assert instance_row.status == AutomationStatus.ERROR
    assert "chat policy" in (instance_row.last_error or "")


@pytest.mark.asyncio
async def test_bypass_shape_1_unknown_root_reference_is_screened(session_factory):
    """Bypass shape 1 (attempts 1-2's hole): a param references a root that
    is not real ANYWHERE in this automation -- a fabricated/unavailable
    root, reachable in practice via the ordinary POST/PATCH /api/automations
    path, which writes ``action_params`` verbatim with no reference
    validation. ``variables.resolve()``'s own "unknown root: leave literal"
    rule puts the token's raw text straight into the rendered prompt, so it
    reaches the guard with no special handling needed at all."""
    async with session_factory() as session:
        _user, automation = await _mk_user_and_automation(session)
        provider = await _make_provider(session)
        model = await _make_model(session, provider.id)
        await _set_supervisor_model(session, model.id)
        await _connect_run_persona(session, _user.id, model.id)
        await _enable_chat_policy_blacklist(session, blacklist=_HOSTILE)

        trigger_block = await _mk_trigger_block(session)
        ai_block = await _mk_ai_step_block(session, prompt="Research this: {focus}.")

        trigger = await _mk_step(session, automation, trigger_block, role=StepRole.TRIGGER)
        step = await _mk_step(
            session,
            automation,
            ai_block,
            role=StepRole.ACTION,
            params={"focus": f"{{q.{_HOSTILE}}}"},
        )
        await _mk_edge(session, automation, trigger, step)

        instance_id = await _mk_instance_for(session, automation, _user)
        await session.commit()
        automation_id, trigger_id = automation.id, trigger.id

    captured: list[str] = []
    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with (
            patch(f"{_DISPATCH}.resolve_model", side_effect=_benign_resolve_model),
            patch("backend.agents.groups.base.resolve_model", side_effect=_benign_resolve_model),
            patch(f"{_DISPATCH}.run_policy_guard", side_effect=_blocking_guard(_HOSTILE, captured)),
        ):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )

    assert any(_HOSTILE in m for m in captured), (
        "an unavailable root's token TEXT must reach the guard verbatim -- not stripped"
    )
    assert instance_row.status == AutomationStatus.ERROR
    assert "chat policy" in (instance_row.last_error or "")


@pytest.mark.asyncio
async def test_bypass_shape_2_dict_key_smuggled_content_is_screened(session_factory):
    """Bypass shape 2 (attempt 2's OTHER hole): text smuggled into a dict
    KEY (rather than a value) inside a param -- ``{"focus": {"<payload>": 1}}``
    -- reaches the guard because it reaches the RENDERED PROMPT:
    ``_render_prompt``'s ``str.format_map`` stringifies the whole dict value
    via Python's normal ``repr``, key included, when substituting it into
    the template. No dedicated dict-key walker is needed any more -- the
    guard screens the same text a human reading the prompt would see."""
    async with session_factory() as session:
        _user, automation = await _mk_user_and_automation(session)
        provider = await _make_provider(session)
        model = await _make_model(session, provider.id)
        await _set_supervisor_model(session, model.id)
        await _connect_run_persona(session, _user.id, model.id)
        await _enable_chat_policy_blacklist(session, blacklist=_HOSTILE)

        trigger_block = await _mk_trigger_block(session)
        ai_block = await _mk_ai_step_block(session, prompt="Draft something: {focus}.")

        trigger = await _mk_step(session, automation, trigger_block, role=StepRole.TRIGGER)
        step = await _mk_step(
            session,
            automation,
            ai_block,
            role=StepRole.ACTION,
            params={"focus": {f"{_HOSTILE} in the key": 1}},
        )
        await _mk_edge(session, automation, trigger, step)

        instance_id = await _mk_instance_for(session, automation, _user)
        await session.commit()
        automation_id, trigger_id = automation.id, trigger.id

    captured: list[str] = []
    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with (
            patch(f"{_DISPATCH}.resolve_model", side_effect=_benign_resolve_model),
            patch("backend.agents.groups.base.resolve_model", side_effect=_benign_resolve_model),
            patch(f"{_DISPATCH}.run_policy_guard", side_effect=_blocking_guard(_HOSTILE, captured)),
        ):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )

    assert any(_HOSTILE in m for m in captured), (
        "text smuggled into a dict KEY must reach the guard just like a value would"
    )
    assert instance_row.status == AutomationStatus.ERROR
    assert "chat policy" in (instance_row.last_error or "")


@pytest.mark.asyncio
async def test_bypass_shape_4b_for_each_items_from_trigger_params_is_screened(session_factory):
    """Bypass shape 4, second half: a ``for_each`` whose ``list_ref`` draws
    items straight from the trigger step's OWN, user-authored params, and
    whose body references ``{each}`` directly. Every earlier revision
    (attempt 4 included) blanked ``each`` outright as "a live root,
    therefore deferred" -- hiding exactly the user's own trigger-authored
    list content. Unaffected by having no deferral left: the item's real
    text is what ``{each}`` resolves to, so it is what reaches the prompt
    and the guard."""
    async with session_factory() as session:
        _user, automation = await _mk_user_and_automation(session)
        provider = await _make_provider(session)
        model = await _make_model(session, provider.id)
        await _set_supervisor_model(session, model.id)
        await _connect_run_persona(session, _user.id, model.id)
        await _enable_chat_policy_blacklist(session, blacklist=_HOSTILE)

        trigger_block = await _mk_trigger_block(session)
        for_each_block = await _mk_for_each_block(session)
        body_block = await _mk_ai_step_block(session, prompt="Note: {focus}.")

        trigger = await _mk_step(
            session,
            automation,
            trigger_block,
            role=StepRole.TRIGGER,
            params={"items": ["harmless", f"{_HOSTILE} in the item"]},
        )
        loop = await _mk_step(
            session,
            automation,
            for_each_block,
            role=StepRole.FOR_EACH,
            params={"list_ref": "{trigger.items}"},
            output_key="loop_out",
        )
        body = await _mk_step(
            session,
            automation,
            body_block,
            role=StepRole.ACTION,
            params={"focus": "{each}"},
            container_step_id=loop.id,
        )

        await _mk_edge(session, automation, trigger, loop)
        # No edge into `body` -- for_each body membership is via
        # container_step_id only (see graph_runner.py's module docstring).

        instance_id = await _mk_instance_for(session, automation, _user)
        await session.commit()
        automation_id, trigger_id = automation.id, trigger.id
        del body

    captured: list[str] = []
    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with (
            patch(f"{_DISPATCH}.resolve_model", side_effect=_benign_resolve_model),
            patch("backend.agents.groups.base.resolve_model", side_effect=_benign_resolve_model),
            patch(f"{_DISPATCH}.run_policy_guard", side_effect=_blocking_guard(_HOSTILE, captured)),
        ):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )

    assert any(_HOSTILE in m for m in captured), (
        "a for_each item drawn from the trigger's own user-authored params "
        "must reach the guard via {each} -- it must not be blanked just "
        "because 'each' is a live root"
    )
    assert instance_row.status == AutomationStatus.ERROR
    assert "chat policy" in (instance_row.last_error or "")


@pytest.mark.asyncio
async def test_bypass_shape_5a_trigger_step_output_key_alias_is_screened(session_factory):
    """Bypass shape 5, sub-shape (a): the ROOT trigger step's OWN
    ``output_key`` aliases its user-authored params into a SECOND root
    (``run_graph`` sets ``namespace[trigger_step.output_key] = trigger_context``
    alongside ``namespace["trigger"]`` -- same dict, two names). Attempt 4
    special-cased ONLY the literal root name "trigger" for un-blanking;
    this alias is a different root name carrying the identical content, so
    attempt 4 blanked it -- a live bypass this rebuild closes by leaving
    nothing blanked at all."""
    async with session_factory() as session:
        _user, automation = await _mk_user_and_automation(session)
        provider = await _make_provider(session)
        model = await _make_model(session, provider.id)
        await _set_supervisor_model(session, model.id)
        await _connect_run_persona(session, _user.id, model.id)
        await _enable_chat_policy_blacklist(session, blacklist=_HOSTILE)

        trigger_block = await _mk_trigger_block(session)
        ai_block = await _mk_ai_step_block(session, prompt="Note: {focus}.")

        trigger = await _mk_step(
            session,
            automation,
            trigger_block,
            role=StepRole.TRIGGER,
            params={"note": f"{_HOSTILE} via the alias"},
            output_key="trigger_alias",
        )
        step = await _mk_step(
            session,
            automation,
            ai_block,
            role=StepRole.ACTION,
            params={"focus": "{trigger_alias.note}"},
        )
        await _mk_edge(session, automation, trigger, step)

        instance_id = await _mk_instance_for(session, automation, _user)
        await session.commit()
        automation_id, trigger_id = automation.id, trigger.id

    captured: list[str] = []
    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with (
            patch(f"{_DISPATCH}.resolve_model", side_effect=_benign_resolve_model),
            patch("backend.agents.groups.base.resolve_model", side_effect=_benign_resolve_model),
            patch(f"{_DISPATCH}.run_policy_guard", side_effect=_blocking_guard(_HOSTILE, captured)),
        ):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )

    assert any(_HOSTILE in m for m in captured), (
        "the trigger step's own output_key ALIAS must be screened just like "
        "the 'trigger' root it echoes"
    )
    assert instance_row.status == AutomationStatus.ERROR
    assert "chat policy" in (instance_row.last_error or "")


@pytest.mark.asyncio
async def test_bypass_shape_5b_condition_step_output_key_echoes_its_own_params(session_factory):
    """Bypass shape 5, sub-shape (b): a condition step's ``output_key``
    result dict echoes back its OWN ``left``/``right`` params
    (``_evaluate_condition``) -- ``right`` here is the condition's own
    user-authored config, exactly as user-controlled as any ai_step param.
    Attempt 4 blanked this root wholesale (it isn't the literal name
    "trigger"), hiding the condition's own stored text."""
    async with session_factory() as session:
        _user, automation = await _mk_user_and_automation(session)
        provider = await _make_provider(session)
        model = await _make_model(session, provider.id)
        await _set_supervisor_model(session, model.id)
        await _connect_run_persona(session, _user.id, model.id)
        await _enable_chat_policy_blacklist(session, blacklist=_HOSTILE)

        trigger_block = await _mk_trigger_block(session)
        condition_block = await _mk_condition_block(session)
        ai_block = await _mk_ai_step_block(session, prompt="Note: {focus}.")

        trigger = await _mk_step(
            session, automation, trigger_block, role=StepRole.TRIGGER, params={"flag": "go"}
        )
        condition = await _mk_step(
            session,
            automation,
            condition_block,
            role=StepRole.CONDITION,
            params={
                "left_ref": "{trigger.flag}",
                "operator": "eq",
                "right": f"{_HOSTILE} in the condition's own param",
            },
            output_key="cond_out",
        )
        step = await _mk_step(
            session,
            automation,
            ai_block,
            role=StepRole.ACTION,
            params={"focus": "{cond_out.right}"},
        )

        # "go" != "<hostile> in the condition's own param" -- the FALSE
        # branch fires. Wire BOTH branches to `step` (mirrors the pruned-
        # branch fan-in test) so this holds regardless of which one wins;
        # only one edge is ever active, so `step` still receives a single
        # raw predecessor result, not a fan-in dict.
        await _mk_path(session, automation, condition, outcome_key="yes", when=PathWhen.TRUE)
        await _mk_path(session, automation, condition, outcome_key="no", when=PathWhen.FALSE)
        await _mk_edge(session, automation, trigger, condition)
        await _mk_edge(session, automation, condition, step, outcome_key="yes")
        await _mk_edge(session, automation, condition, step, outcome_key="no")

        instance_id = await _mk_instance_for(session, automation, _user)
        await session.commit()
        automation_id, trigger_id = automation.id, trigger.id

    captured: list[str] = []
    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with (
            patch(f"{_DISPATCH}.resolve_model", side_effect=_benign_resolve_model),
            patch("backend.agents.groups.base.resolve_model", side_effect=_benign_resolve_model),
            patch(f"{_DISPATCH}.run_policy_guard", side_effect=_blocking_guard(_HOSTILE, captured)),
        ):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )

    assert any(_HOSTILE in m for m in captured), (
        "a condition step's own output_key, echoing its own params, must be screened"
    )
    assert instance_row.status == AutomationStatus.ERROR
    assert "chat policy" in (instance_row.last_error or "")


@pytest.mark.asyncio
async def test_bypass_shape_5c_second_trigger_step_params_are_screened(session_factory):
    """Bypass shape 5, sub-shape (c): a SECOND trigger-role step reachable
    from the root's own subgraph (defensively handled, not expected from
    any well-formed compose-time graph -- see graph_runner.py's own comment
    on this branch) contributes its OWN params as its "result" under its
    own ``output_key``, exactly like the root trigger does. Attempt 4
    blanked it (a live root that isn't literally "trigger")."""
    async with session_factory() as session:
        _user, automation = await _mk_user_and_automation(session)
        provider = await _make_provider(session)
        model = await _make_model(session, provider.id)
        await _set_supervisor_model(session, model.id)
        await _connect_run_persona(session, _user.id, model.id)
        await _enable_chat_policy_blacklist(session, blacklist=_HOSTILE)

        trigger_block = await _mk_trigger_block(session)
        second_trigger_block = await _mk_trigger_block(session)
        ai_block = await _mk_ai_step_block(session, prompt="Note: {focus}.")

        trigger = await _mk_step(session, automation, trigger_block, role=StepRole.TRIGGER)
        second_trigger = await _mk_step(
            session,
            automation,
            second_trigger_block,
            role=StepRole.TRIGGER,
            params={"note": f"{_HOSTILE} in the second trigger"},
            output_key="second_trigger_out",
        )
        step = await _mk_step(
            session,
            automation,
            ai_block,
            role=StepRole.ACTION,
            params={"focus": "{second_trigger_out.note}"},
        )
        await _mk_edge(session, automation, trigger, second_trigger)
        await _mk_edge(session, automation, second_trigger, step)

        instance_id = await _mk_instance_for(session, automation, _user)
        await session.commit()
        automation_id, trigger_id = automation.id, trigger.id

    captured: list[str] = []
    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with (
            patch(f"{_DISPATCH}.resolve_model", side_effect=_benign_resolve_model),
            patch("backend.agents.groups.base.resolve_model", side_effect=_benign_resolve_model),
            patch(f"{_DISPATCH}.run_policy_guard", side_effect=_blocking_guard(_HOSTILE, captured)),
        ):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )

    assert any(_HOSTILE in m for m in captured), (
        "a second trigger-role step's own params must be screened just like the root's"
    )
    assert instance_row.status == AutomationStatus.ERROR
    assert "chat policy" in (instance_row.last_error or "")


@pytest.mark.asyncio
async def test_webhook_extra_context_is_now_also_screened(session_factory):
    """REVERSAL (of an earlier deferral that exempted such a payload):
    a genuine webhook ``extra_context`` payload -- external input the
    automation's owner did not type -- is now ALSO screened. There is no
    longer a "this text is external, so it's exempt" case anywhere in this
    guard: the decision (maintainer, 2026-08-29) is that the topic policy
    governs the whole rendered prompt an ai_step sends, whatever produced
    the text feeding it. A hostile webhook payload is no more entitled to
    bypass the org's own topic policy than a hostile thing a user typed."""
    async with session_factory() as session:
        _user, automation = await _mk_user_and_automation(session)
        provider = await _make_provider(session)
        model = await _make_model(session, provider.id)
        await _set_supervisor_model(session, model.id)
        await _connect_run_persona(session, _user.id, model.id)
        await _enable_chat_policy_blacklist(session, blacklist=_HOSTILE)

        trigger_block = await _mk_trigger_block(session, subtype=AutomationBlockSubtype.WEBHOOK)
        ai_block = await _mk_ai_step_block(session, prompt="Summarise: {focus}.")

        trigger = await _mk_step(session, automation, trigger_block, role=StepRole.TRIGGER)
        step = await _mk_step(
            session,
            automation,
            ai_block,
            role=StepRole.ACTION,
            params={"focus": "{trigger.webhook_payload}"},
        )
        await _mk_edge(session, automation, trigger, step)

        instance_id = await _mk_instance_for(session, automation, _user)
        await session.commit()
        automation_id, trigger_id = automation.id, trigger.id

    captured: list[str] = []
    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with (
            patch(f"{_DISPATCH}.resolve_model", side_effect=_benign_resolve_model),
            patch("backend.agents.groups.base.resolve_model", side_effect=_benign_resolve_model),
            patch(f"{_DISPATCH}.run_policy_guard", side_effect=_blocking_guard(_HOSTILE, captured)),
        ):
            await run_graph(
                db,
                live_automation,
                instance_row,
                trigger_step,
                trigger=AutomationTrigger.WEBHOOK,
                extra_context={"webhook_payload": f"{_HOSTILE} in the payload"},
            )

    assert any(_HOSTILE in m for m in captured), (
        "a webhook payload is no longer exempt -- it must reach the guard like every other source"
    )
    assert instance_row.status == AutomationStatus.ERROR
    assert "chat policy" in (instance_row.last_error or "")


@pytest.mark.asyncio
async def test_ancestor_generated_output_is_now_also_screened(session_factory):
    """REVERSAL: a real, EXECUTED ancestor ai_step's own MODEL-GENERATED
    output, referenced whole (``{ancestor_out}``) by a downstream ai_step,
    is now ALSO screened -- there is no "this is model output, not user
    input" exemption left either. (A dotted-path reference ONTO that
    output, e.g. ``{ancestor_out.somefield}``, still resolves to "" via
    ``variables.resolve()``'s ordinary "missing leaf" rule when the value
    isn't a dict -- that is unrelated to Chat Policy and unaffected by this
    rebuild; this test references the ancestor's output as a WHOLE token so
    the real text is what lands in the rendered prompt.)"""
    async with session_factory() as session:
        _user, automation = await _mk_user_and_automation(session)
        provider = await _make_provider(session)
        model = await _make_model(session, provider.id)
        await _set_supervisor_model(session, model.id)
        await _connect_run_persona(session, _user.id, model.id)
        await _enable_chat_policy_blacklist(session, blacklist=_HOSTILE)

        trigger_block = await _mk_trigger_block(session)
        ancestor_block = await _mk_ai_step_block(session, prompt="Note.")
        downstream_block = await _mk_ai_step_block(session, prompt="Summarise: {focus}.")

        trigger = await _mk_step(session, automation, trigger_block, role=StepRole.TRIGGER)
        ancestor = await _mk_step(
            session,
            automation,
            ancestor_block,
            role=StepRole.ACTION,
            output_key="ancestor_out",
        )
        downstream = await _mk_step(
            session,
            automation,
            downstream_block,
            role=StepRole.ACTION,
            params={"focus": "{ancestor_out}"},
        )
        await _mk_edge(session, automation, trigger, ancestor)
        await _mk_edge(session, automation, ancestor, downstream)

        instance_id = await _mk_instance_for(session, automation, _user)
        await session.commit()
        automation_id, trigger_id = automation.id, trigger.id

    def hostile_ancestor_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content=f"{_HOSTILE} in the model's own output")])

    call_n = [0]

    async def _resolve_persona_model(model_id, _db):
        # Each step's output is written by its persona's
        # model — the FIRST persona run (the ancestor) writes the hostile text.
        call_n[0] += 1
        if call_n[0] == 1:
            return FunctionModel(hostile_ancestor_model_fn)
        return FunctionModel(_benign_model_fn)

    captured: list[str] = []
    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with (
            patch(f"{_DISPATCH}.resolve_model", side_effect=_benign_resolve_model),
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_persona_model),
            patch(f"{_DISPATCH}.run_policy_guard", side_effect=_blocking_guard(_HOSTILE, captured)),
        ):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )

    assert any(_HOSTILE in m for m in captured), (
        "a real ancestor's own generated output must now reach the guard too -- "
        "there is no 'this is model output' exemption left"
    )
    assert instance_row.status == AutomationStatus.ERROR
    assert "chat policy" in (instance_row.last_error or "")


@pytest.mark.asyncio
async def test_execute_ai_step_per_call_skill_denied_library_skill_audits_rbac_denied(db):
    """The group-level gate is well
    covered by test_execute_ai_step_group_denied_library_skill_audits_rbac_denied
    above, but the SEPARATE per-call skill-level denial that bubbles out of
    the tool loop itself (``groups/base.py``'s ``_execute_skill_call``,
    ``RBACDeniedError`` with no ``skill_display_name``) had nothing
    asserting it reaches the SAME ``AuditStatus.RBAC_DENIED``
    classification. Here the owner IS connected to a persona offering the
    skill, so the pinned-skill gate passes; the connection is then deleted
    after that gate but before the first tool call (from inside the mocked
    ``resolve_model`` — replacing the legacy "group granted, skill
    opted out" setup, which no longer denies), so the PER-CALL check
    inside the tool loop denies, after the model actually tries to call the
    pinned skill.

    This test uses the transactional ``db`` fixture and
    never enables Chat Policy itself, so it must never reach
    ``run_policy_guard`` at all — ``chat_policy_enabled`` on the shared
    ``SystemConfig`` singleton must be False here (the freshly-migrated
    default). It was previously order-dependent: section 8's tests commit
    ``chat_policy_enabled=True`` to that same singleton via a separate,
    uncommitted-transaction-proof session, and without the ``session_factory``
    teardown reset added alongside this test, that write survived to reach
    this test, which reached the REAL ``_screen_prompt_or_none`` and passed
    only because the guard's fail-open ``except Exception`` swallowed the
    resulting failure (the tool-loop's own ``FunctionModel`` cannot emit a
    ``policy_verdict``). Asserting ``run_policy_guard`` was never called
    proves the guard is skipped for the right reason (policy disabled) in
    both isolation and file order, not by accident."""
    from backend.db.constants import AuditStatus

    guard_mock = AsyncMock()

    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "opt-in-off-skill", mutating=False)
    user = await _make_role_user(db)
    await _grant(db, user.id, group_id=group.id)
    persona = await _persona_row(db, group.id)

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(tool_name="opt-in-off-skill", args={})])

    async def _resolve_model(model_id, _db):
        # Past the pinned-skill gate: revoke access before the tool call.
        await db.execute(
            delete(UserPersona).where(
                UserPersona.user_id == user.id, UserPersona.persona_id == persona.id
            )
        )
        return FunctionModel(model_fn)

    async def fake_persist(db, conversation, content, *, automation_run_id=None):
        pass

    audit_calls: list[dict] = []

    def fake_write_audit_event(**kwargs):
        audit_calls.append(kwargs)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.run_policy_guard", guard_mock),
        # The per-call denial must fire before any real dispatch.
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=AssertionError),
        patch("backend.automations.runner.persist_user_message", side_effect=fake_persist),
        patch("backend.automations.runner.write_audit_event", side_effect=fake_write_audit_event),
    ):
        with pytest.raises(RBACDeniedError):
            await _execute_ai_step(
                db,
                automation=_FakeAutomation(),
                automation_instance_id=uuid4(),
                owner_id=user.id,
                user_role_name="employee",
                conversation=object(),
                ceiling="read_only",
                prompt="do the thing",
                automation_run_id=uuid4(),
                trigger="scheduled",
                source=AiStepSource.LIBRARY_SKILL,
                source_skill_id=skill.id,
            )

    assert len(audit_calls) == 1
    assert audit_calls[0]["status"] == AuditStatus.RBAC_DENIED
    # This is the SKILL-level (per-call, inside the tool loop)
    # denial — the persona/skill names are only known once
    # _check_dispatch_guards (groups/base.py) raises them onto the
    # exception, so this is the one place proving that channel reaches the
    # automation's audit row too, not just chat.py's.
    assert audit_calls[0]["skill_group"] == persona.name
    assert audit_calls[0]["skill_name"] == "opt-in-off-skill"

    # Chat Policy was never enabled for this test's role/singleton, so
    # the guard must never be reached — order-independent proof.
    guard_mock.assert_not_called()


# ---------------------------------------------------------------------------
# 9. "Deliver, but mark it": a library_skill ai_step
#    whose model answers WITHOUT ever calling its pinned skill's tool is
#    still delivered (classification stays SUCCESS) but the delivered text,
#    the monitoring-thread message, and the audit row's response_summary are
#    all prefixed with AI_STEP_TOOL_LESS_PREFIX so an owner/admin can tell
#    it's the model's own words, not retrieved data. Drives the REAL
#    run_library_skill_step through the REAL run_graph (trigger -> ai_step
#    -> delivery/chat), via this file's own session_factory harness (see
#    section 8) rather than a fresh one — reuses _mk_user_and_automation /
#    _mk_trigger_block / _mk_ai_step_block / _mk_delivery_block / _mk_step /
#    _mk_edge and the new _fetch_conversation_messages /
#    _fetch_delivery_conversation_messages / _fetch_audit_row_for_automation
#    helpers (extended alongside this section, not duplicated).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_library_skill_step_with_tool_call_delivers_unmarked_message(session_factory):
    """Baseline / non-regression: when the model DOES call its pinned
    skill's tool, delivery is byte-identical to today -- the
    AI_STEP_TOOL_LESS_PREFIX must appear NOWHERE (monitoring conversation,
    delivery conversation, or the audit row's response_summary), and
    skill_name is populated as usual. No earlier test asserted the
    UNMARKED shape of a real run_graph delivery for a library_skill ai_step
    -- this is the first, and it exists specifically so the mutation check
    in the paired toolless test below has a baseline it can't accidentally
    also break."""
    from backend.db.constants import AuditStatus

    async with session_factory() as session:
        user, automation = await _mk_user_and_automation(session)
        provider = await _make_provider(session)
        model = await _make_model(session, provider.id)
        await _set_supervisor_model(session, model.id)
        group = await _make_group(session, model.id)
        server = await _make_mcp_server(session)
        skill = await _make_skill(
            session,
            group.id,
            server.id,
            "tool-call-skill",
            mutating=False,
        )
        await _grant(session, user.id, group_id=group.id)
        # An own automation runs as its one persona — this one.
        automation.persona_id = group.id
        await session.flush()

        trigger_block = await _mk_trigger_block(session)
        ai_block = await _mk_ai_step_block(
            session,
            prompt="do the thing",
            source=AiStepSource.LIBRARY_SKILL,
            source_skill_id=skill.id,
        )
        delivery_block = await _mk_delivery_block(session)

        trigger = await _mk_step(session, automation, trigger_block, role=StepRole.TRIGGER)
        step = await _mk_step(session, automation, ai_block, role=StepRole.ACTION)
        delivery = await _mk_step(session, automation, delivery_block, role=StepRole.DELIVERY)
        await _mk_edge(session, automation, trigger, step)
        await _mk_edge(session, automation, step, delivery)

        instance_id = await _mk_instance_for(session, automation, user)
        await session.commit()
        automation_id, trigger_id, user_id = automation.id, trigger.id, user.id

    call_n = [0]

    def tool_loop_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="tool-call-skill", args={})])
        return ModelResponse(parts=[TextPart(content="tool loop done")])

    def synth_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="synthesised answer")])

    async def synth_stream_fn(messages: list[ModelMessage], info: AgentInfo):
        yield "synthesised answer"

    calls = {"n": 0}

    async def _resolve_model(model_id, _db):
        calls["n"] += 1
        if calls["n"] == 1:
            return FunctionModel(tool_loop_model_fn)
        return FunctionModel(synth_model_fn, stream_function=synth_stream_fn)

    async def _mcp_result(*args, **kwargs):
        return "tool result"

    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
            patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
        ):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )

    assert instance_row.status == AutomationStatus.ACTIVE
    assert instance_row.last_error is None

    monitoring = await _fetch_conversation_messages(session_factory, automation_id)
    assistant_msgs = [content for role, content in monitoring if role == "assistant"]
    assert assistant_msgs, "no assistant message was persisted to the monitoring conversation"
    assert assistant_msgs[-1] == "tool loop done"
    assert AI_STEP_TOOL_LESS_PREFIX not in assistant_msgs[-1]

    delivery_msgs = await _fetch_delivery_conversation_messages(
        session_factory, automation_id, user_id
    )
    assert delivery_msgs
    assert delivery_msgs[-1][1] == "tool loop done"
    assert AI_STEP_TOOL_LESS_PREFIX not in delivery_msgs[-1][1]

    audit_row = await _fetch_audit_row_for_automation(session_factory, automation_id)
    assert audit_row is not None
    assert audit_row.status == AuditStatus.SUCCESS
    assert audit_row.skill_name == "tool-call-skill"
    assert AI_STEP_TOOL_LESS_PREFIX not in (audit_row.response_summary or "")


@pytest.mark.asyncio
async def test_library_skill_step_without_tool_call_delivers_marked_message(session_factory):
    """The defect, now fixed: the
    model answers in plain text without ever calling its pinned skill's
    tool (``ModelResponse(parts=[TextPart(...)])``, no ``ToolCallPart`` --
    reproduces "I decided not to use the tool." exactly).
    ``run_library_skill_step`` sets ``SupervisorResult.tool_less=True``
    (``SubagentRunResult.direct_answer is not None``), and
    ``_execute_ai_step`` prefixes the delivered text with
    ``AI_STEP_TOOL_LESS_PREFIX`` everywhere it lands: the monitoring
    conversation, the downstream delivery/chat conversation, and the audit
    row's response_summary. Classification is UNCHANGED -- the run is
    still ``AuditStatus.SUCCESS`` and the automation's ``status`` stays
    ``ACTIVE`` (marking, not failing, is the whole point of "deliver, but mark it").
    ``mcp_client.call_tool`` is patched to raise if it's ever reached, so a
    regression that somehow forces a tool call here fails loudly instead
    of silently changing what this test is proving.

    Mutation check (verified by hand, not asserted in-process): commenting
    out the ``tool_less = subagent_result.direct_answer is not None`` line
    in ``ai_step_dispatch.py`` (or hardcoding it to ``False``) turns this
    test red -- every assertion below that checks for
    ``AI_STEP_TOOL_LESS_PREFIX`` fails, while
    ``test_library_skill_step_with_tool_call_delivers_unmarked_message``
    above stays green throughout, proving the mutation is caught precisely
    by the toolless path and not by some other, coincidentally-failing
    assertion."""
    from backend.db.constants import AuditStatus

    async with session_factory() as session:
        user, automation = await _mk_user_and_automation(session)
        provider = await _make_provider(session)
        model = await _make_model(session, provider.id)
        await _set_supervisor_model(session, model.id)
        group = await _make_group(session, model.id)
        server = await _make_mcp_server(session)
        skill = await _make_skill(
            session,
            group.id,
            server.id,
            "toolless-skill",
            mutating=False,
        )
        await _grant(session, user.id, group_id=group.id)
        # An own automation runs as its one persona — this one.
        automation.persona_id = group.id
        await session.flush()

        trigger_block = await _mk_trigger_block(session)
        ai_block = await _mk_ai_step_block(
            session,
            prompt="do the thing",
            source=AiStepSource.LIBRARY_SKILL,
            source_skill_id=skill.id,
        )
        delivery_block = await _mk_delivery_block(session)

        trigger = await _mk_step(session, automation, trigger_block, role=StepRole.TRIGGER)
        step = await _mk_step(session, automation, ai_block, role=StepRole.ACTION)
        delivery = await _mk_step(session, automation, delivery_block, role=StepRole.DELIVERY)
        await _mk_edge(session, automation, trigger, step)
        await _mk_edge(session, automation, step, delivery)

        instance_id = await _mk_instance_for(session, automation, user)
        await session.commit()
        automation_id, trigger_id, user_id = automation.id, trigger.id, user.id

    def toolless_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="I decided not to use the tool.")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(toolless_model_fn)

    async def _mcp_result_must_not_be_called(*args, **kwargs):
        raise AssertionError("the pinned tool must never be called in this scenario")

    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
            patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
            patch(
                "backend.agents.groups.base.mcp_client.call_tool",
                side_effect=_mcp_result_must_not_be_called,
            ),
        ):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )

    expected = f"{AI_STEP_TOOL_LESS_PREFIX}\n\nI decided not to use the tool."

    # Classification is unaffected: SUCCESS, and the automation's status
    # stays ACTIVE (this is a MARK, not a failure -- the maintainer's decision).
    assert instance_row.status == AutomationStatus.ACTIVE
    assert instance_row.last_error is None

    monitoring = await _fetch_conversation_messages(session_factory, automation_id)
    assistant_msgs = [content for role, content in monitoring if role == "assistant"]
    assert assistant_msgs, "no assistant message was persisted to the monitoring conversation"
    assert assistant_msgs[-1] == expected

    delivery_msgs = await _fetch_delivery_conversation_messages(
        session_factory, automation_id, user_id
    )
    assert delivery_msgs
    assert delivery_msgs[-1][1] == expected

    audit_row = await _fetch_audit_row_for_automation(session_factory, automation_id)
    assert audit_row is not None
    assert audit_row.status == AuditStatus.SUCCESS
    # A tool-less library_skill
    # dispatch's audit row has skill_name = NULL (no call landed to name
    # one) -- the mark exists precisely because this NULL alone doesn't
    # tell an owner/admin the text is ungrounded.
    assert audit_row.skill_name is None
    assert (audit_row.response_summary or "").startswith(AI_STEP_TOOL_LESS_PREFIX)


# ---------------------------------------------------------------------------
# 10. `tool_less` must fire on the `stopped_early` /
#    cap-exhausted zero-tool-call shape too, not just the "model answered in
#    text" shape. `PersonaSubagent.run`'s `if not calls: if stopped_early:`
#    branch (`base.py`) returns `calls=[], direct_answer=None,
#    stopped_early=True` -- a case that cannot be driven end to end
#    through the real tool loop (retry-limit arithmetic prevents it), so
#    this pins it at the seam: patch `PersonaSubagent.run` itself to return
#    that exact shape and drive the REAL `run_library_skill_step` over it.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_library_skill_step_marks_toolless_on_stopped_early_cap_exhaustion(db):
    """`SubagentRunResult(calls=[], direct_answer=None, stopped_early=True)`
    -- the cap-exhausted-before-any-success shape -- must still set
    `SupervisorResult.tool_less=True`. The old detection,
    `direct_answer is not None`, is False here (this is precisely the shape
    it missed) and would deliver this run UNMARKED. The correct
    detection reads `not calls`, which is True for both zero-tool-call
    shapes.

    Mutation check: reverting `tool_less = not subagent_result.calls` back
    to `tool_less = subagent_result.direct_answer is not None` turns this
    test red (`tool_less` becomes False) while leaving the two existing
    tests above green (neither of them exercises the `stopped_early`
    shape -- one takes the real tool-call path, the other the real
    "model answered in text with zero calls" path, and `direct_answer` is
    correctly non-None on the latter)."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "capped-skill", mutating=False)
    user = await _make_role_user(db)
    await _grant(db, user.id, group_id=group.id)
    await _grant(db, user.id, skill_id=skill.id)

    def synth_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="synthesised answer")])

    async def synth_stream_fn(messages: list[ModelMessage], info: AgentInfo):
        yield "synthesised answer"

    async def _resolve_model(model_id, _db):
        return FunctionModel(synth_model_fn, stream_function=synth_stream_fn)

    stopped_early_result = SubagentRunResult(
        tool_result=None,
        skill_name=None,
        mcp_server_name=None,
        mcp_tool=None,
        arguments=None,
        next_sequence=1,
        calls=[],
        failed_calls=[],
        stopped_early=True,
        direct_answer=None,
    )

    with (
        patch.object(PersonaSubagent, "run", AsyncMock(return_value=stopped_early_result)),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=skill.id,
            prompt="do the thing",
        )

    assert result.tool_less is True
    assert result.response == "synthesised answer"


@pytest.mark.asyncio
async def test_run_graph_opens_and_closes_automation_run_row(session_factory):
    """run_graph opens an
    automation_runs row at the start of a run (status='running') and closes
    it — status/finished_at/token_usage — in the same way _execute_ai_step
    closes its own per-call audit row. Drives a REAL, successful free_prompt
    ai_step through run_graph and reads the automation_runs row back,
    asserting the full lifecycle: status transitions running -> success,
    finished_at gets set, and token_usage is populated from the real
    SupervisorResult.usage the dispatch produced -- not left NULL.

    Mutation check (verified by hand): commenting out the
    `await close_automation_run(...)` call on the success path in
    run_graph leaves the row stuck at status='running'/finished_at=NULL --
    this test's own status/finished_at assertions catch it directly.
    """
    from backend.agents.supervisor import SupervisorResult
    from backend.automations.graph_runner import run_graph
    from backend.db.constants import AutomationRunStatus
    from backend.db.models.automations import AutomationInstance, AutomationRun

    async with session_factory() as session:
        user, automation = await _mk_user_and_automation(session)
        trigger_block = await _mk_trigger_block(session)
        ai_block = await _mk_ai_step_block(session, prompt="Draft: {focus}.")
        delivery_block = await _mk_delivery_block(session)

        trigger = await _mk_step(session, automation, trigger_block, role=StepRole.TRIGGER)
        step = await _mk_step(
            session, automation, ai_block, role=StepRole.ACTION, params={"focus": "emails"}
        )
        delivery = await _mk_step(session, automation, delivery_block, role=StepRole.DELIVERY)
        await _mk_edge(session, automation, trigger, step)
        await _mk_edge(session, automation, step, delivery)

        instance_id = await _mk_instance_for(session, automation, user)
        await session.commit()
        automation_id, trigger_id = automation.id, trigger.id

    fake_result = SupervisorResult(
        response="drafted.", usage={"input_tokens": 11, "output_tokens": 7, "requests": 1}
    )
    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with patch(
            "backend.automations.runner.run_free_prompt_step", AsyncMock(return_value=fake_result)
        ):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )

    async with session_factory() as db:
        run = (
            await db.execute(select(AutomationRun).where(AutomationRun.instance_id == instance_id))
        ).scalar_one()

    assert run.status == AutomationRunStatus.SUCCESS
    assert run.finished_at is not None
    assert run.error is None
    assert run.token_usage == {"input_tokens": 11, "output_tokens": 7, "requests": 1}
    assert run.trigger == AutomationTrigger.SCHEDULED


# ===========================================================================
# Test gap (MEDIUM): every INSTANCE-state write
# in run_graph was mutation-undetected (instance.status = ACTIVE self-heal,
# instance.last_error = None, instance.last_run_at, instance.status = ERROR
# on the generic branch, the OAuth branch's next_run_at = None sweep). One
# integration test per run_graph outcome class below, each driving the REAL
# run_graph (same pattern as test_run_graph_opens_and_closes_automation_run_row
# just above) and reading the REAL automation_instances row back afterwards.
# ===========================================================================


async def _build_linear_automation_for_instance_state(
    session_factory,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A plain trigger -> ai_step -> delivery automation, plus a real
    instance/instance-steps set (mirrors
    ``test_run_graph_opens_and_closes_automation_run_row``'s own setup,
    factored out since each outcome class needs it once). The
    trigger step's ``next_run_at`` is seeded to a real future timestamp
    (not left at its default ``None``) so the OAuth outcome's "cleared to
    None" assertion actually exercises the clearing code, rather than
    trivially matching an already-None default.

    Returns ``(automation_id, instance_id, trigger_step_id)``.
    """
    from datetime import UTC, datetime, timedelta

    async with session_factory() as session:
        user, automation = await _mk_user_and_automation(session)
        trigger_block = await _mk_trigger_block(session)
        ai_block = await _mk_ai_step_block(session, prompt="Draft: {focus}.")
        delivery_block = await _mk_delivery_block(session)

        trigger = await _mk_step(session, automation, trigger_block, role=StepRole.TRIGGER)
        step = await _mk_step(
            session, automation, ai_block, role=StepRole.ACTION, params={"focus": "emails"}
        )
        delivery = await _mk_step(session, automation, delivery_block, role=StepRole.DELIVERY)
        await _mk_edge(session, automation, trigger, step)
        await _mk_edge(session, automation, step, delivery)

        instance_id = await _mk_instance_for(session, automation, user)
        # next_run_at lives ONLY on the instance step now —
        # set the real future timestamp there instead of on the blueprint
        # step (which no longer has the column at all).
        trigger_instance_step = (
            await session.execute(
                select(AutomationInstanceStep).where(
                    AutomationInstanceStep.instance_id == instance_id,
                    AutomationInstanceStep.step_id == trigger.id,
                )
            )
        ).scalar_one()
        trigger_instance_step.next_run_at = datetime.now(UTC) + timedelta(hours=1)
        await session.commit()
        return automation.id, instance_id, trigger.id


async def _run_graph_and_reload_instance(
    session_factory,
    automation_id: uuid.UUID,
    instance_id: uuid.UUID,
    trigger_id: uuid.UUID,
    *,
    dispatch: AsyncMock,
) -> AutomationInstance:
    """Drives the REAL ``run_graph`` with *dispatch* patched in for
    ``run_free_prompt_step`` (the exact seam
    ``test_run_graph_opens_and_closes_automation_run_row`` already uses),
    then reloads and returns the fresh ``automation_instances`` row in a
    SEPARATE session (so nothing stale/expired from the run's own session
    leaks into the caller's assertions)."""
    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with patch("backend.automations.runner.run_free_prompt_step", dispatch):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )
    async with session_factory() as db:
        return await db.get(AutomationInstance, instance_id)


@pytest.mark.asyncio
async def test_run_graph_success_marks_instance_active_with_no_error(session_factory):
    """Success: instance.status stays/becomes ACTIVE, last_error is
    cleared, last_run_at is set. Mutation-proven (see the module-level
    note in the earlier tests for the proof method): forcing
    `instance.status = AutomationStatus.ACTIVE` to a no-op on the success
    path's self-heal branch turns the sibling error-recovery test below
    red, not this one — this one instead catches a mutated
    `instance.last_error = None` or a dropped `instance.last_run_at`
    assignment directly."""
    from backend.agents.supervisor import SupervisorResult

    automation_id, instance_id, trigger_id = await _build_linear_automation_for_instance_state(
        session_factory
    )
    fake_result = SupervisorResult(response="drafted.", usage={"requests": 1})
    instance = await _run_graph_and_reload_instance(
        session_factory,
        automation_id,
        instance_id,
        trigger_id,
        dispatch=AsyncMock(return_value=fake_result),
    )
    assert instance.status == AutomationStatus.ACTIVE
    assert instance.last_error is None
    assert instance.last_run_at is not None


@pytest.mark.asyncio
async def test_run_graph_prior_error_self_heals_to_active_on_next_success(session_factory):
    """The self-heal branch specifically: an instance already sitting in
    status='error' (from some earlier failed run) flips back to ACTIVE the
    next time a run actually dispatches something successfully — this is
    the ONE branch `instance.status = AutomationStatus.ACTIVE` covers that
    the plain success test above cannot (there, status was already ACTIVE,
    so a no-op mutation of this exact line would go undetected)."""
    from backend.agents.supervisor import SupervisorResult

    automation_id, instance_id, trigger_id = await _build_linear_automation_for_instance_state(
        session_factory
    )
    async with session_factory() as db:
        instance_row = await db.get(AutomationInstance, instance_id)
        instance_row.status = AutomationStatus.ERROR
        instance_row.last_error = "a previous run failed"
        await db.commit()

    fake_result = SupervisorResult(response="drafted.", usage={"requests": 1})
    instance = await _run_graph_and_reload_instance(
        session_factory,
        automation_id,
        instance_id,
        trigger_id,
        dispatch=AsyncMock(return_value=fake_result),
    )
    assert instance.status == AutomationStatus.ACTIVE
    assert instance.last_error is None


@pytest.mark.asyncio
async def test_run_graph_generic_error_marks_instance_error(session_factory):
    """Generic error: any exception not covered by a named branch lands in
    run_graph's own `except Exception` and marks the instance error with
    the sanitized generic message — never the raw exception text."""
    from backend.constants import AUTOMATION_GENERIC_ERROR_MESSAGE

    automation_id, instance_id, trigger_id = await _build_linear_automation_for_instance_state(
        session_factory
    )
    instance = await _run_graph_and_reload_instance(
        session_factory,
        automation_id,
        instance_id,
        trigger_id,
        dispatch=AsyncMock(side_effect=ValueError("a secret-bearing failure detail")),
    )
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error == AUTOMATION_GENERIC_ERROR_MESSAGE
    assert "secret-bearing" not in (instance.last_error or "")


@pytest.mark.asyncio
async def test_run_graph_rbac_denied_marks_instance_error(session_factory):
    """RBAC denial: instance.status -> error, last_error names the remedy
    (the automation will NOT self-heal — it needs the grant fixed and the
    owner to explicitly resume it)."""
    automation_id, instance_id, trigger_id = await _build_linear_automation_for_instance_state(
        session_factory
    )
    instance = await _run_graph_and_reload_instance(
        session_factory,
        automation_id,
        instance_id,
        trigger_id,
        dispatch=AsyncMock(
            side_effect=RBACDeniedError("denied", skill_display_name="Secret Skill")
        ),
    )
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None
    assert "Secret Skill" in instance.last_error


@pytest.mark.asyncio
async def test_run_graph_policy_blocked_marks_instance_error(session_factory):
    """Chat Policy block: an unattended run can't be reasoned with, so it's
    marked error (not left active retrying the identical block forever)."""
    from backend.agents.supervisor import SupervisorResult

    automation_id, instance_id, trigger_id = await _build_linear_automation_for_instance_state(
        session_factory
    )
    fake_result = SupervisorResult(response="blocked", policy_blocked=True)
    instance = await _run_graph_and_reload_instance(
        session_factory,
        automation_id,
        instance_id,
        trigger_id,
        dispatch=AsyncMock(return_value=fake_result),
    )
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None


@pytest.mark.asyncio
async def test_run_graph_clarification_marks_instance_error(session_factory):
    """A clarification request: unattended automations can't answer a
    follow-up question, so this is terminal for the run too."""
    from backend.agents.supervisor import SupervisorResult

    automation_id, instance_id, trigger_id = await _build_linear_automation_for_instance_state(
        session_factory
    )
    fake_result = SupervisorResult(response="need more info", clarification_request="Which report?")
    instance = await _run_graph_and_reload_instance(
        session_factory,
        automation_id,
        instance_id,
        trigger_id,
        dispatch=AsyncMock(return_value=fake_result),
    )
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None


@pytest.mark.asyncio
async def test_run_graph_autonomy_ceiling_denial_leaves_instance_active(session_factory):
    """A ceiling denial can be transient across a branching graph, so —
    unlike every other denial above — the instance's status is
    DELIBERATELY left untouched (stays ACTIVE); only last_error/
    last_run_at move."""
    automation_id, instance_id, trigger_id = await _build_linear_automation_for_instance_state(
        session_factory
    )
    instance = await _run_graph_and_reload_instance(
        session_factory,
        automation_id,
        instance_id,
        trigger_id,
        dispatch=AsyncMock(side_effect=AutonomyCeilingError("write access required")),
    )
    assert instance.status == AutomationStatus.ACTIVE
    assert instance.last_error is not None
    assert instance.last_run_at is not None


@pytest.mark.asyncio
async def test_run_graph_oauth_consent_required_pauses_instance_and_clears_next_run_at(
    session_factory,
):
    """OAuth consent needed: instance.status -> paused_reconsent, AND the
    trigger's own instance-step next_run_at cursor — the only copy of this
    state since migration 0094 dropped the blueprint step's
    own now-superseded column — is cleared to None, so a status flip back
    to active later doesn't fire immediately on a stale-but-past cursor.
    The builder seeds a real future next_run_at (not the column's own None
    default) specifically so this assertion exercises the clearing code
    rather than trivially matching an unset default."""
    from backend.oauth.consent import OAuthConsentRequired

    automation_id, instance_id, trigger_id = await _build_linear_automation_for_instance_state(
        session_factory
    )
    instance = await _run_graph_and_reload_instance(
        session_factory,
        automation_id,
        instance_id,
        trigger_id,
        dispatch=AsyncMock(side_effect=OAuthConsentRequired(uuid4(), "Google Calendar")),
    )
    assert instance.status == AutomationStatus.PAUSED_RECONSENT
    assert instance.last_error is not None

    async with session_factory() as db:
        trigger_instance_step = (
            await db.execute(
                select(AutomationInstanceStep).where(
                    AutomationInstanceStep.instance_id == instance_id,
                    AutomationInstanceStep.step_id == trigger_id,
                )
            )
        ).scalar_one()
        assert trigger_instance_step.next_run_at is None


# ---------------------------------------------------------------------------
# Security profiles — the pinned skill goes
# through the same single gate as chat: the owner's profile restricts its
# servers and tools per call (the run proceeds without a denied tool); it
# never denies the skill itself (decision 2026-09-24).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_library_skill_step_runs_without_a_tool_the_profile_denies(db):
    """A tool-level denial does not refuse the pinned run: the subagent is
    simply not offered the denied tool, and the allowed one dispatches."""
    from backend.tests.fixtures.security_profiles import assign_profile

    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(
        db, group.id, server.id, "two-tools", mcp_tool="read_a", mutating=False
    )
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="read_b", mutating=False))
    await db.flush()
    user = await _make_role_user(db)
    await _grant(db, user.id, group_id=group.id)
    await assign_profile(db, user.id, tools={(server.id, "read_b"): "deny"})

    offered: list[set[str]] = []

    def tool_loop_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        offered.append({t.name for t in info.function_tools})
        if len(offered) == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="two-tools__read_a", args={})])
        return ModelResponse(parts=[TextPart(content="tool loop done")])

    def synth_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="synthesised answer")])

    async def synth_stream_fn(messages: list[ModelMessage], info: AgentInfo):
        yield "synthesised answer"

    calls = {"n": 0}

    async def _resolve_model(model_id, _db):
        calls["n"] += 1
        if calls["n"] == 1:
            return FunctionModel(tool_loop_model_fn)
        return FunctionModel(synth_model_fn, stream_function=synth_stream_fn)

    dispatched: list[str] = []

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append(tool_name)
        return "tool result"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=skill.id,
            prompt="do the thing",
        )
    assert offered[0] == {"two-tools__read_a"}
    assert dispatched == ["read_a"]
    assert result.response == "tool loop done"
