"""Integration tests for the tool-error policy.

Covers the checklist:
  1. Each ``system_config.tool_error_policy`` value behaves correctly
     (terminate / retry_read_only / retry_all).
  2. ``mutating=None`` is treated as mutating under retry_read_only
     (fail-safe — the same rule the automation autonomy ceiling uses).
  3. The SANITIZED error (not the raw upstream body/URL) reaches the model
     via ``ModelRetry``.
  4. A retried failure still writes its ``audit_tool_call_steps`` row (status
     error) + ``error`` trace event.
  5. Repeated failures cannot exceed ``DEFAULT_TOOL_CALL_HARD_LIMIT`` total
     attempts.
  6. ``Supervisor._synthesise`` is grounded in ALL calls, not just the last
     (a regression from before the persona-keyed runs).
  7. ``stopped_early`` produces a "stopped early" synthesis prompt +
     ``step_limit_reached`` trace event.
  8. A zero-tool-call loop answers gracefully (``direct_answer``) instead of
     raising (the legacy ``SkillSelectionError``, since deleted).
  9. A failed turn is not smoothed over — the synthesis prompt/system-prompt
     explicitly labels failures and forbids fabricating success.

Tests 1-5 and 8 drive a real ``Agent`` + pydantic-ai ``FunctionModel`` against
the real ``PersonaSubagent`` tool loop (same style as
``test_multi_step_subagent.py``), mocking only the true external seams (the
MCP call, ``resolve_model``). Tests 6, 7, 9 unit-test
``Supervisor._synthesise``/``Supervisor.run()`` directly (same style as
``test_agent_coordination.py``), mocking the LLM ``Agent`` class since the
prompt CONTENT, not the tool-dispatch engine, is what's under test there.
"""

import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.groups.base import PersonaSubagent, SubagentToolCall
from backend.agents.llm import _retry_feedback_of
from backend.agents.supervisor import Supervisor, synthesise_tool_calls
from backend.constants import DEFAULT_PGCRYPTO_KEY, DEFAULT_TOOL_CALL_HARD_LIMIT
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStepStatus,
    ToolErrorPolicy,
    TraceEventType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AuditToolCallStep
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.mcp_client.client import McpCallError
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.fixtures.persona_access import (
    conversation_selecting,
    grant_via_persona,
    make_persona,
    offer_skill,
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
    """Let fire-and-forget audit/trace writer tasks complete before asserting on them."""
    import asyncio

    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


# ---------------------------------------------------------------------------
# Fixture builders (duplicated from test_multi_step_subagent.py by convention
# -- each integration test file owns its own local fixture helpers).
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


async def _make_group(db: AsyncSession, model_id: uuid.UUID, *, name: str | None = None) -> Persona:
    """A persona on *model_id* — skill groups are gone; the
    helper keeps its legacy name so the tests read unchanged: a "group"
    here is the persona the skills are offered by."""
    return await make_persona(db, model_id=model_id, name=name)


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
    mutating: bool | None = None,
) -> Skill:
    skill = Skill(
        name=name,
        display_name=name,
        enabled=True,
    )
    db.add(skill)
    await db.flush()
    db.add(
        SkillTool(
            skill_id=skill.id,
            mcp_server_id=server_id,
            mcp_tool="test_tool",
            mutating=mutating,
        )
    )
    await db.flush()
    # *group_id* is the offering persona's id (see ``_make_group``).
    await offer_skill(db, group_id, skill.id)
    return skill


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


async def _grant(db: AsyncSession, user_id: uuid.UUID, *, skill_id: uuid.UUID) -> Persona:
    """The skill's group persona offers it and the role's users
    are connected to that persona. Returns the persona a run is scoped to."""
    return await grant_via_persona(db, user_id=user_id, skill_id=skill_id)


async def _steps_for(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AuditToolCallStep]:
    result = await db.execute(
        select(AuditToolCallStep)
        .where(AuditToolCallStep.audit_tool_call_id == audit_event_id)
        .order_by(AuditToolCallStep.position)
    )
    return list(result.scalars().all())


async def _set_tool_error_policy(db: AsyncSession, policy: str) -> None:
    """Get-or-create the system_config singleton with the given tool_error_policy."""
    config = await db.get(SystemConfig, 1)
    if config is None:
        config = SystemConfig(id=1, tool_error_policy=policy)
        db.add(config)
    else:
        config.tool_error_policy = policy
    await db.flush()


# ---------------------------------------------------------------------------
# Test 1 — terminate policy never retries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_terminate_policy_never_retries(db):
    """policy=terminate: a failed call raises immediately, no ModelRetry round-trip."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "read-only-skill", mutating=False)
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)
    await _set_tool_error_policy(db, ToolErrorPolicy.TERMINATE)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        return ModelResponse(parts=[ToolCallPart(tool_name="read-only-skill", args={})])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    async def _mcp_fail(*args, **kwargs):
        raise McpCallError("MCP server 'x' returned 500: boom")

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_fail),
    ):
        with pytest.raises(McpCallError):
            await subagent.run(
                user_id=user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="do it",
                db=db,
            )

    # Exactly one attempt — terminate means no ModelRetry round-trip.
    assert call_n[0] == 1

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert len(steps) == 1
    assert steps[0].status == AuditStepStatus.ERROR.value


# ---------------------------------------------------------------------------
# Test 2 — retry_read_only retries a read-only skill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retry_read_only_retries_readonly_skill_then_succeeds(db):
    """policy=retry_read_only (default) + mutating=False: fails once, model retries, succeeds."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "read-only-skill", mutating=False)
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)
    # Deliberately do NOT set system_config — exercises the DB-default fallback
    # (retry_read_only) when the singleton row is absent.

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] <= 2:
            # Attempt 1 fails; the ModelRetry feedback prompts attempt 2, which
            # succeeds. Stop calling once a real result has been seen.
            return ModelResponse(parts=[ToolCallPart(tool_name="read-only-skill", args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    mcp_calls = [0]

    async def _mcp_flaky(*args, **kwargs):
        mcp_calls[0] += 1
        if mcp_calls[0] == 1:
            raise McpCallError("MCP server 'x' returned 500: transient boom")
        return "recovered"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_flaky),
    ):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="do it",
            db=db,
        )

    assert mcp_calls[0] == 2
    assert len(result.calls) == 1
    assert result.calls[0].tool_result == "recovered"
    assert len(result.failed_calls) == 1
    assert result.failed_calls[0]["skill_name"] == "read-only-skill"

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert [s.status for s in steps] == [AuditStepStatus.ERROR.value, AuditStepStatus.SUCCESS.value]
    assert [s.position for s in steps] == [0, 1]


# ---------------------------------------------------------------------------
# Test 3 — retry_read_only fails safe on mutating=True and mutating=None
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mutating_value", [True, None], ids=["mutating-true", "mutating-none"])
async def test_retry_read_only_fails_safe_on_non_read_only(db, mutating_value):
    """policy=retry_read_only: mutating=True OR None (unclassified) never retries."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "risky-skill", mutating=mutating_value)
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)
    await _set_tool_error_policy(db, ToolErrorPolicy.RETRY_READ_ONLY)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        return ModelResponse(parts=[ToolCallPart(tool_name="risky-skill", args={})])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    async def _mcp_fail(*args, **kwargs):
        raise McpCallError("MCP server 'x' returned 500: boom")

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_fail),
    ):
        with pytest.raises(McpCallError):
            await subagent.run(
                user_id=user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="do it",
                db=db,
            )

    assert call_n[0] == 1, "fail-safe: no retry for mutating=True/None under retry_read_only"

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert len(steps) == 1
    assert steps[0].status == AuditStepStatus.ERROR.value


# ---------------------------------------------------------------------------
# Test 4 — retry_all retries a mutating skill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retry_all_retries_mutating_skill(db):
    """policy=retry_all: even a mutating skill is retried."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "mutating-skill", mutating=True)
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)
    await _set_tool_error_policy(db, ToolErrorPolicy.RETRY_ALL)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] <= 2:
            return ModelResponse(parts=[ToolCallPart(tool_name="mutating-skill", args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    mcp_calls = [0]

    async def _mcp_flaky(*args, **kwargs):
        mcp_calls[0] += 1
        if mcp_calls[0] == 1:
            raise McpCallError("MCP server 'x' returned 500: transient boom")
        return "done"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_flaky),
    ):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="do it",
            db=db,
        )

    assert mcp_calls[0] == 2
    assert len(result.calls) == 1
    assert result.calls[0].tool_result == "done"


# ---------------------------------------------------------------------------
# Test 5 — the model sees the SANITIZED error, never a raw HTML/URL body
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sanitized_error_reaches_model_not_raw_html(db):
    """A raw HTML error page + internal URL in the exception must NOT reach the model.

    Simulates the real leak source: backend/api_wrappers/http_transport.py's
    WrapperDispatchError embeds `resp.text[:300]` + the raw request URL
    verbatim on a non-2xx response — exactly the shape that must be sanitized
    before it becomes a ModelRetry message.
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "read-only-skill", mutating=False)
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)
    await _set_tool_error_policy(db, ToolErrorPolicy.RETRY_READ_ONLY)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    RAW_HTML_LEAK = (
        "HTTP 500 from https://internal-service.corp.example:9443/secret/path: "
        "<!DOCTYPE html><html><head><title>500</title></head>"
        "<body><h1>Internal Server Error</h1><p>stack trace leaked here</p></body></html>"
    )

    captured_feedback: list[str] = []
    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="read-only-skill", args={})])
        last_request = messages[-1]
        for part in last_request.parts:
            if (retry := _retry_feedback_of(part)) is not None:
                captured_feedback.append(str(retry[0]))
        return ModelResponse(parts=[TextPart(content="gave up")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    async def _mcp_fail(*args, **kwargs):
        raise McpCallError(RAW_HTML_LEAK)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_fail),
    ):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="do it",
            db=db,
        )

    assert call_n[0] == 2
    assert len(captured_feedback) == 1
    feedback = captured_feedback[0]
    # The model must NEVER see the raw HTML markup or the internal URL/host.
    assert "<html" not in feedback.lower()
    assert "<!doctype" not in feedback.lower()
    assert "internal-service.corp.example" not in feedback
    assert "stack trace leaked here" not in feedback

    # But the RAW error IS still recorded in the audit trail (unchanged
    # earlier behaviour — sanitization applies only to the LLM-visible path).
    # Only ONE tool call is ever attempted here: it fails, the model is told
    # (sanitized) and gives up in prose rather than retrying again.
    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert len(steps) == 1
    assert steps[0].status == AuditStepStatus.ERROR.value
    assert "internal-service.corp.example" in steps[0].response_summary

    # The turn ended gracefully (model gave up after being told, honestly, that
    # its call failed) rather than crashing — the zero-tool-call grace.
    assert result.calls == []
    assert result.direct_answer == "gave up"
    assert len(result.failed_calls) == 1
    assert "<html" not in result.failed_calls[0]["error"].lower()


# ---------------------------------------------------------------------------
# Test 6 — repeated failures cannot exceed DEFAULT_TOOL_CALL_HARD_LIMIT
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repeated_failures_bounded_by_cap(db):
    """A model whose tool call ALWAYS fails cannot retry past DEFAULT_TOOL_CALL_HARD_LIMIT.

    With retry_all + always-failing, every attempt is retried until the
    per-turn attempt budget (bounded independently of pydantic-ai's own
    tool_calls/request usage accounting -- see the `_execute_skill_call`
    docstring) runs out; the LAST attempt (the one that would exhaust the
    budget) terminates instead of retrying, so the turn raises rather than
    looping forever.
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "always-fails", mutating=True)
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)
    await _set_tool_error_policy(db, ToolErrorPolicy.RETRY_ALL)
    # A budget-less run is an automation step: it follows the persona's
    # automation limit, pinned here to the old default.
    persona.automation_tool_call_hard_limit = DEFAULT_TOOL_CALL_HARD_LIMIT
    await db.flush()

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        # Always retries the same tool -- never gives up on its own.
        return ModelResponse(parts=[ToolCallPart(tool_name="always-fails", args={})])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    mcp_call_count = [0]

    async def _mcp_always_fails(*args, **kwargs):
        mcp_call_count[0] += 1
        raise McpCallError(f"boom {mcp_call_count[0]}")

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_always_fails),
    ):
        with pytest.raises(McpCallError):
            await subagent.run(
                user_id=user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="do it forever",
                db=db,
            )

    # Bounded at exactly the cap -- never a 6th attempt.
    assert mcp_call_count[0] == DEFAULT_TOOL_CALL_HARD_LIMIT

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert len(steps) == DEFAULT_TOOL_CALL_HARD_LIMIT
    assert all(s.status == AuditStepStatus.ERROR.value for s in steps)
    assert [s.position for s in steps] == list(range(DEFAULT_TOOL_CALL_HARD_LIMIT))


# ---------------------------------------------------------------------------
# Test 7 — zero-tool-call loop answers gracefully
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zero_tool_call_loop_returns_direct_answer(db):
    """The model answers in prose without EVER calling a tool -- graceful, not an error."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "some-skill")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="Hi there! How can I help?")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="hello",
            db=db,
        )

    assert result.calls == []
    assert result.stopped_early is False
    assert result.direct_answer == "Hi there! How can I help?"

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert steps == []


# ---------------------------------------------------------------------------
# Test 8 — synthesise_tool_calls sees ALL calls, not just the last
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_synthesise_grounds_answer_in_all_calls():
    """The legacy bug: only the LAST call's result reached the synthesis prompt.

    Direct unit test of `synthesise_tool_calls` (was `Supervisor._synthesise`
    before the persona-keyed runs) -- patches the LLM Agent class + the
    streaming runner to capture the actual prompt text without a real LLM call.
    """
    captured_inputs: list = []

    def _agent_factory(model, *, output_type, instructions):
        return MagicMock()

    async def _fake_run_streaming(agent, input_val, **kwargs):
        captured_inputs.append(input_val)
        return "ok"

    call_a = SubagentToolCall(
        skill_name="skill-a",
        mcp_server_name="srv",
        mcp_tool="tool_a",
        arguments={"x": 1},
        tool_result="RESULT-FROM-CALL-A",
    )
    call_b = SubagentToolCall(
        skill_name="skill-b",
        mcp_server_name="srv",
        mcp_tool="tool_b",
        arguments={"y": 2},
        tool_result="RESULT-FROM-CALL-B",
    )

    with (
        patch("backend.agents.supervisor.Agent", side_effect=_agent_factory),
        patch(
            "backend.agents.supervisor.run_agent_streaming_fallback",
            side_effect=_fake_run_streaming,
        ),
    ):
        response = await synthesise_tool_calls(
            MagicMock(),
            "what happened?",
            [call_a, call_b],
            message_history=[],
            audit_event_id=uuid.uuid4(),
            seq=[0],
        )

    assert response == "ok"
    assert len(captured_inputs) == 1
    prompt = captured_inputs[0]
    assert isinstance(prompt, str)
    # BOTH calls must be present -- not just the last (call_b).
    assert "RESULT-FROM-CALL-A" in prompt, "first call's result was dropped from the prompt"
    assert "RESULT-FROM-CALL-B" in prompt
    assert "skill-a" in prompt
    assert "skill-b" in prompt


# ---------------------------------------------------------------------------
# Test 9 — honest failure synthesis: failures are labeled, never smoothed over
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_synthesise_labels_failures_and_forbids_fabrication():
    """A failed call must be plainly labeled FAILED, and the model told never to
    fabricate success from other context (e.g. an attached file).

    Regression guard for the observed-live bug: every tool call failed, and the
    model produced a confident answer anyway by reading the attached file
    itself instead of honestly reporting the failure.
    """
    captured_inputs: list = []
    captured_system_prompts: list = []

    def _agent_factory(model, *, output_type, instructions):
        captured_system_prompts.append(instructions)
        return MagicMock()

    async def _fake_run_streaming(agent, input_val, **kwargs):
        captured_inputs.append(input_val)
        return "ok"

    with (
        patch("backend.agents.supervisor.Agent", side_effect=_agent_factory),
        patch(
            "backend.agents.supervisor.run_agent_streaming_fallback",
            side_effect=_fake_run_streaming,
        ),
    ):
        await synthesise_tool_calls(
            MagicMock(),
            "did the import work?",
            [],  # no successful calls -- everything failed
            failed_calls=[
                {
                    "skill_name": "import-records",
                    "mcp_tool": "import_file",
                    "error": "The tool call failed with a non-JSON (HTML) error response.",
                }
            ],
            message_history=[],
            audit_event_id=uuid.uuid4(),
            seq=[0],
        )

    prompt = captured_inputs[0]
    assert "FAILED" in prompt
    assert "import-records" in prompt
    assert "non-JSON (HTML) error response" in prompt

    system_prompt = captured_system_prompts[0]
    assert "FAILED" in system_prompt
    assert "never claim" in system_prompt.lower()


# ---------------------------------------------------------------------------
# Test 10 — stopped_early surfaces a step_limit_reached trace + honest wording
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stopped_early_emits_step_limit_trace_and_prompt_note():
    """`synthesise_tool_calls` sees stopped_early and its prompt tells the model to say so."""
    captured_inputs: list = []

    def _agent_factory(model, *, output_type, instructions):
        return MagicMock()

    async def _fake_run_streaming(agent, input_val, **kwargs):
        captured_inputs.append(input_val)
        return "ok"

    call_a = SubagentToolCall(
        skill_name="skill-a",
        mcp_server_name="srv",
        mcp_tool="tool_a",
        arguments={},
        tool_result="partial result",
    )

    with (
        patch("backend.agents.supervisor.Agent", side_effect=_agent_factory),
        patch(
            "backend.agents.supervisor.run_agent_streaming_fallback",
            side_effect=_fake_run_streaming,
        ),
    ):
        await synthesise_tool_calls(
            MagicMock(),
            "do five things",
            [call_a],
            stopped_early=True,
            message_history=[],
            audit_event_id=uuid.uuid4(),
            seq=[0],
        )

    prompt = captured_inputs[0]
    assert "stopped" in prompt.lower()
    assert "maximum" in prompt.lower() or "step" in prompt.lower()


@pytest.mark.asyncio
async def test_supervisor_run_emits_step_limit_reached_trace_event(db):
    """Full Supervisor.run() flow: a stopped-early SubagentRunResult emits
    `step_limit_reached` (not just the flag sitting unused)."""
    from backend.agents.groups.base import SubagentRunResult

    provider = await _make_provider(db)
    supervisor_model = await _make_model(db, provider.id)
    group = await _make_group(db, supervisor_model.id, name="stopped-early-group")
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "some-skill")
    user = await _make_role_user(db)

    config = await db.get(SystemConfig, 1)
    if config is None:
        config = SystemConfig(id=1)
        db.add(config)
    await db.flush()
    await set_system_models(db, "supervisor", supervisor_model.id)

    persona = await _grant(db, user.id, skill_id=skill.id)
    conversation = await conversation_selecting(db, user.id, persona.id)

    stub_call = SubagentToolCall(
        skill_name=skill.name,
        mcp_server_name=server.display_name,
        mcp_tool="test_tool",
        arguments={},
        tool_result="partial",
    )
    stub_result = SubagentRunResult(
        tool_result="partial",
        skill_name=skill.name,
        mcp_server_name=server.display_name,
        mcp_tool="test_tool",
        arguments={},
        next_sequence=10,
        calls=[stub_call],
        stopped_early=True,
    )

    from dataclasses import dataclass

    @dataclass
    class _RouteToSkill:
        skill_name: str
        action: str = "route"

    def _mock_run_result(output):
        result = AsyncMock()
        result.output = output
        result.all_messages = MagicMock(return_value=[])
        return result

    async def _async_iter(items):
        for item in items:
            yield item

    captured_trace_events: list = []

    def _capture_trace(audit_event_id, sequence, event_type, actor, payload=None):
        captured_trace_events.append(event_type)

    with (
        patch("backend.providers.registry.resolve_model") as mock_resolve,
        patch("backend.agents.supervisor.Agent") as mock_agent_class,
        patch("backend.agents.supervisor.PersonaSubagent") as mock_subagent_cls,
        patch("backend.agents.supervisor.write_trace_event", side_effect=_capture_trace),
        patch("backend.agents.groups.base.write_trace_event"),
    ):
        mock_model = AsyncMock()
        mock_resolve.return_value = mock_model

        mock_agent = AsyncMock()
        mock_agent_class.return_value = mock_agent
        mock_agent.run.return_value = _mock_run_result(_RouteToSkill(skill_name=skill.name))
        mock_stream_result = MagicMock()
        mock_stream_result.stream_text = MagicMock(
            return_value=_async_iter(["I got partway through."])
        )
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__.return_value = mock_stream_result
        mock_agent.run_stream = MagicMock(return_value=mock_ctx)

        mock_subagent_instance = AsyncMock()
        mock_subagent_instance.run.return_value = stub_result
        mock_subagent_cls.return_value = mock_subagent_instance

        supervisor = Supervisor()
        result = await supervisor.run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=1,
            message="do five things",
            db=db,
            conversation_id=conversation.id,
        )

    assert TraceEventType.STEP_LIMIT_REACHED in captured_trace_events
    assert result.response == "I got partway through."
