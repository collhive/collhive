"""Integration tests for the AdminAgent native tool loop.

The tool loop is the ONLY behavior of ``AdminAgent.run`` (it retired
the ``system_config.admin_agent_tools_enabled``-gated draft-and-Save path).
Covers:

  1. **A tool call executes through the safety chokepoint.** A real
     ``Agent`` driven by a deterministic ``FunctionModel`` calls the
     ``list_automation_blocks`` Admin Control tool; the call reaches
     ``run_admin_tool`` (proven via an ``audit_trace_events`` row, actor=
     ``admin_agent``, status ``success``) and its result feeds the final
     ``AdminAgentResponse``.
  2. **Bounded** — a model that never stops requesting the tool is capped at
     ``ADMIN_AGENT_MAX_TOOL_CALLS_PER_TURN`` real dispatches; the turn does not crash and
     returns a graceful text response instead of raising.
  3. **The ``navigate`` view-plane tool, end-to-end through
     the agent loop.** A FunctionModel calls ``navigate`` for the
     automation-blocks page, then answers in text -> the resulting
     ``AdminAgentResponse.actions`` contains the resolved ``NavigateTo`` for
     the real ``/admin/automations/blocks`` route, and the call is audited through
     ``run_admin_tool`` exactly like any other tool.

Tests drive a real ``Agent`` + pydantic-ai ``FunctionModel`` against the real
``AdminAgent`` tool loop — mocking only true external seams (``resolve_model``,
so no live LLM). This exercises the real per-call wrapper (``run_admin_tool``),
the actual safety chokepoint, exactly like ``test_multi_step_subagent.py``
does for the GroupSubagent loop.
"""

import asyncio
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import backend.admin_agent.agent as admin_agent_module
from backend.admin_agent.actions import NavigateTo
from backend.admin_agent.agent import AdminAgent, AdminAgentResponse
from backend.constants import ADMIN_AGENT_MAX_TOOL_CALLS_PER_TURN
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.db.models.automations import AutomationBlock
from backend.db.models.governance import AgentTraceEvent
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.fixtures.prompt_capture import prompt_of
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


async def _make_provider_and_model(db: AsyncSession) -> LlmModel:
    """Seed a provider + model row to satisfy the FK — resolve_model is patched
    away in every test here, so no real credentials/decryption are exercised."""
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"test-provider-{uuid.uuid4()}",
        base_url="https://example.com",
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(
        provider_id=provider.id, model_identifier="test-model", display_name="Test Model"
    )
    db.add(model)
    await db.flush()
    return model


async def _make_block(db: AsyncSession, *, display_name: str) -> AutomationBlock:
    block = AutomationBlock(
        kind="action",
        subtype="ai_step",
        display_name=display_name,
        enabled=True,
        max_autonomy="read_only",
    )
    db.add(block)
    await db.flush()
    return block


async def _drain_background_tasks() -> None:
    """Let fire-and-forget audit/trace writer tasks complete before asserting."""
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
# 1. A tool call runs through run_admin_tool and reaches the answer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_call_runs_through_run_admin_tool_and_reaches_response(db):
    admin = await _make_admin_user(db)
    model_row = await _make_provider_and_model(db)
    await _make_block(db, display_name="Daily Digest")

    await set_system_models(db, "admin_agent", model_row.id)
    await db.flush()

    call_state = {"n": 0}

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_state["n"] += 1
        if call_state["n"] == 1:
            assert "list_automation_blocks" in [t.name for t in info.function_tools]
            # The system prompt is MINIMAL and tool-focused — NOT a full-platform
            # context dump (tools replace the static inventory).
            # Guard against the dump leaking back in.
            system_text = prompt_of(messages)
            assert "## Skill Groups" not in system_text and "## MCP Servers" not in system_text, (
                "the system prompt must not contain the full-platform dump"
            )
            assert "Admin Control tools" in system_text
            return ModelResponse(parts=[ToolCallPart(tool_name="list_automation_blocks", args={})])
        # The tools path uses output_type=str (no structured `final_result`
        # tool) — after the tool result, the model answers in plain text, which
        # AdminAgent wraps into AdminAgentResponse(text=..., actions=[]).
        return ModelResponse(parts=[TextPart(content="Found the Daily Digest block.")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    audit_event_id = uuid.uuid4()

    with patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve_model):
        result = await AdminAgent().run(
            prompt="what automation blocks exist?",
            audit_event_id=audit_event_id,
            seq=[0],
            actor=admin,
        )

    assert isinstance(result, AdminAgentResponse)
    assert result.text == "Found the Daily Digest block."
    assert result.actions == []
    assert call_state["n"] == 2  # one tool-call round-trip + the final answer

    await _drain_background_tasks()
    rows = await _trace_rows(db, audit_event_id)
    tool_result_rows = [r for r in rows if r.event_type == TraceEventType.TOOL_RESULT]
    assert len(tool_result_rows) == 1
    row = tool_result_rows[0]
    assert row.actor == "admin_agent"
    assert row.payload["tool"] == "list_automation_blocks"
    assert row.payload["status"] == "success"


# ---------------------------------------------------------------------------
# 2. Bounded — a runaway model is capped at ADMIN_AGENT_MAX_TOOL_CALLS_PER_TURN
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_on_path_loop_bounded_by_max_tool_calls_per_turn(db):
    """A model that never stops calling the tool is bounded — the turn does
    NOT crash; it returns a graceful text response, and the tool actually
    dispatched (through run_admin_tool) exactly ADMIN_AGENT_MAX_TOOL_CALLS_PER_TURN times."""
    admin = await _make_admin_user(db)
    model_row = await _make_provider_and_model(db)

    await set_system_models(db, "admin_agent", model_row.id)
    await db.flush()

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        # Always ask for another call — never finishes on its own.
        return ModelResponse(parts=[ToolCallPart(tool_name="list_automation_blocks", args={})])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    real_run_admin_tool = admin_agent_module.run_admin_tool
    call_count = 0

    async def _counting_run_admin_tool(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return await real_run_admin_tool(*args, **kwargs)

    with (
        patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve_model),
        patch("backend.admin_agent.agent.run_admin_tool", side_effect=_counting_run_admin_tool),
    ):
        result = await AdminAgent().run(
            prompt="do it forever",
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor=admin,
        )

    assert call_count == ADMIN_AGENT_MAX_TOOL_CALLS_PER_TURN
    assert isinstance(result, AdminAgentResponse)
    assert "limit" in result.text.lower()
    assert result.actions == []


# ---------------------------------------------------------------------------
# 3. get_automation_block runs through the agent loop (only `list` was
#    previously exercised end-to-end)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_on_path_get_automation_block_runs_through_run_admin_tool(db):
    admin = await _make_admin_user(db)
    model_row = await _make_provider_and_model(db)
    block = await _make_block(db, display_name="Daily Digest")

    await set_system_models(db, "admin_agent", model_row.id)
    await db.flush()

    call_state = {"n": 0}

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_state["n"] += 1
        if call_state["n"] == 1:
            assert "get_automation_block" in [t.name for t in info.function_tools]
            return ModelResponse(
                parts=[
                    ToolCallPart(tool_name="get_automation_block", args={"block_id": str(block.id)})
                ]
            )
        return ModelResponse(parts=[TextPart(content="That block is Daily Digest.")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    audit_event_id = uuid.uuid4()

    with patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve_model):
        result = await AdminAgent().run(
            prompt="tell me about the Daily Digest block",
            audit_event_id=audit_event_id,
            seq=[0],
            actor=admin,
        )

    assert isinstance(result, AdminAgentResponse)
    assert result.text == "That block is Daily Digest."
    assert result.actions == []

    await _drain_background_tasks()
    rows = await _trace_rows(db, audit_event_id)
    tool_result_rows = [r for r in rows if r.event_type == TraceEventType.TOOL_RESULT]
    assert len(tool_result_rows) == 1
    row = tool_result_rows[0]
    assert row.actor == "admin_agent"
    assert row.payload["tool"] == "get_automation_block"
    assert row.payload["status"] == "success"


# ---------------------------------------------------------------------------
# 4. Multi-tool-call turn — two distinct tools in one turn, both audited
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_on_path_multi_tool_call_turn_both_calls_audited(db):
    admin = await _make_admin_user(db)
    model_row = await _make_provider_and_model(db)
    block = await _make_block(db, display_name="Weekly Report")

    await set_system_models(db, "admin_agent", model_row.id)
    await db.flush()

    call_state = {"n": 0}

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_state["n"] += 1
        if call_state["n"] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="list_automation_blocks", args={})])
        if call_state["n"] == 2:
            return ModelResponse(
                parts=[
                    ToolCallPart(tool_name="get_automation_block", args={"block_id": str(block.id)})
                ]
            )
        return ModelResponse(parts=[TextPart(content="Here is the block detail.")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    audit_event_id = uuid.uuid4()

    with patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve_model):
        result = await AdminAgent().run(
            prompt="list blocks then show me the Weekly Report one",
            audit_event_id=audit_event_id,
            seq=[0],
            actor=admin,
        )

    assert isinstance(result, AdminAgentResponse)
    assert result.text == "Here is the block detail."
    assert result.actions == []
    assert call_state["n"] == 3  # two tool round-trips + the final answer

    await _drain_background_tasks()
    rows = await _trace_rows(db, audit_event_id)
    tool_result_rows = [r for r in rows if r.event_type == TraceEventType.TOOL_RESULT]
    assert len(tool_result_rows) == 2
    tools_called = {r.payload["tool"] for r in tool_result_rows}
    assert tools_called == {"list_automation_blocks", "get_automation_block"}
    for row in tool_result_rows:
        assert row.actor == "admin_agent"
        assert row.payload["status"] == "success"
    # Stays comfortably within the per-turn cap.
    assert len(tool_result_rows) < ADMIN_AGENT_MAX_TOOL_CALLS_PER_TURN


# ---------------------------------------------------------------------------
# 5. Error / not-found result — the run does not crash; the model reacts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_on_path_tool_error_result_does_not_crash_the_run(db):
    """get_automation_block called with an unknown id -> run_admin_tool
    returns an `error` AdminToolResult (NotFoundError caught, never raised
    past the wrapper) -> the model sees the error and answers in text. The
    run must complete normally, not raise."""
    admin = await _make_admin_user(db)
    model_row = await _make_provider_and_model(db)

    await set_system_models(db, "admin_agent", model_row.id)
    await db.flush()

    unknown_id = uuid.uuid4()
    call_state = {"n": 0}

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_state["n"] += 1
        if call_state["n"] == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="get_automation_block", args={"block_id": str(unknown_id)}
                    )
                ]
            )
        # The model sees the error result and reports it in plain text rather
        # than crashing the turn.
        return ModelResponse(parts=[TextPart(content="I couldn't find that automation block.")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    audit_event_id = uuid.uuid4()

    with patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve_model):
        result = await AdminAgent().run(
            prompt="show me a block that doesn't exist",
            audit_event_id=audit_event_id,
            seq=[0],
            actor=admin,
        )

    assert isinstance(result, AdminAgentResponse)
    assert result.text == "I couldn't find that automation block."
    assert result.actions == []

    await _drain_background_tasks()
    rows = await _trace_rows(db, audit_event_id)
    error_rows = [r for r in rows if r.event_type == TraceEventType.ERROR]
    assert len(error_rows) == 1
    row = error_rows[0]
    assert row.actor == "admin_agent"
    assert row.payload["tool"] == "get_automation_block"
    assert row.payload["status"] == "error"
    # No success row for this call.
    assert not [r for r in rows if r.event_type == TraceEventType.TOOL_RESULT]


# ---------------------------------------------------------------------------
# 6. navigate tool -> NavigateTo action end-to-end
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_on_path_navigate_tool_emits_navigate_to_action(db):
    """The model calls the navigate tool for the automation-blocks page; the
    turn's AdminAgentResponse.actions carries the resolved NavigateTo for the
    real admin route, and the call is audited through run_admin_tool like any
    other tool (tools-path AgentActions now come from tool calls, not
    structured output — see agent.py's _run_with_tools)."""
    admin = await _make_admin_user(db)
    model_row = await _make_provider_and_model(db)

    await set_system_models(db, "admin_agent", model_row.id)
    await db.flush()

    call_state = {"n": 0}

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_state["n"] += 1
        if call_state["n"] == 1:
            assert "navigate" in [t.name for t in info.function_tools]
            return ModelResponse(
                parts=[ToolCallPart(tool_name="navigate", args={"page": "automation_blocks"})]
            )
        return ModelResponse(parts=[TextPart(content="Opening the automation blocks page.")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    audit_event_id = uuid.uuid4()

    with patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve_model):
        result = await AdminAgent().run(
            prompt="open the automation blocks page",
            audit_event_id=audit_event_id,
            seq=[0],
            actor=admin,
        )

    assert isinstance(result, AdminAgentResponse)
    assert result.text == "Opening the automation blocks page."
    assert result.actions == [NavigateTo(route="/admin/automations/blocks")]
    assert call_state["n"] == 2

    await _drain_background_tasks()
    rows = await _trace_rows(db, audit_event_id)
    tool_result_rows = [r for r in rows if r.event_type == TraceEventType.TOOL_RESULT]
    assert len(tool_result_rows) == 1
    row = tool_result_rows[0]
    assert row.actor == "admin_agent"
    assert row.payload["tool"] == "navigate"
    assert row.payload["status"] == "success"


# ---------------------------------------------------------------------------
# 7. The tool result carries the actual block DATA to the model, not just a
#    bare status (guards against the bug that motivated the tool loop).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_on_path_tool_result_carries_block_data_to_model(db):
    admin = await _make_admin_user(db)
    model_row = await _make_provider_and_model(db)
    await _make_block(db, display_name="Distinctive Block Name XYZ")

    await set_system_models(db, "admin_agent", model_row.id)
    await db.flush()

    call_state = {"n": 0}
    seen_tool_return_content: list = []

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_state["n"] += 1
        if call_state["n"] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="list_automation_blocks", args={})])
        # Second invocation: the tool's return value must be present in the
        # message history handed back to the model.
        for m in messages:
            for p in getattr(m, "parts", []):
                if isinstance(p, ToolReturnPart) and p.tool_name == "list_automation_blocks":
                    seen_tool_return_content.append(p.content)
        return ModelResponse(parts=[TextPart(content="Found it.")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve_model):
        result = await AdminAgent().run(
            prompt="what automation blocks exist?",
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor=admin,
        )

    assert isinstance(result, AdminAgentResponse)
    assert result.text == "Found it."
    assert len(seen_tool_return_content) == 1, (
        "the model's second invocation must see exactly one "
        "list_automation_blocks tool-return message"
    )
    # The tool-return content is the real AdminToolResult payload (via
    # AdminToolResult.model_dump(mode="json")) — not a bare status string.
    # Prove it carries the actual seeded block's data.
    serialized = str(seen_tool_return_content[0])
    assert "Distinctive Block Name XYZ" in serialized, (
        "the tool-return content the model sees must contain the seeded "
        f"block's real display_name, got: {serialized!r}"
    )


# ---------------------------------------------------------------------------
# 8. an answer cut off by the model's output limit is kept and
#    flagged — the panel shows the note, there is no Continue.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "expected"), [("length", True), ("stop", False)])
async def test_a_length_stopped_answer_is_kept_and_flagged(db, reason, expected):
    admin = await _make_admin_user(db)
    model_row = await _make_provider_and_model(db)
    await set_system_models(db, "admin_agent", model_row.id)
    await db.flush()

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(
            parts=[TextPart(content="There are three blocks: trigger, condition and")],
            finish_reason=reason,
        )

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve_model):
        result = await AdminAgent().run(
            prompt="list the block kinds", audit_event_id=uuid.uuid4(), seq=[0], actor=admin
        )
    assert result.text == "There are three blocks: trigger, condition and"
    assert result.cut_off is expected
    assert result.cut_off_reason == ("length" if expected else None)
