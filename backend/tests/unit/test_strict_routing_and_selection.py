"""Unit tests for strict routing/selection + output_validation_retry surfacing.

All tests are hermetic: FunctionModel or TestModel, no live LLM, no database.
"""

from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.agents.llm import (
    _messages_to_debug,
    debug_mode_ctx,
    run_agent_with_retry,
)
from backend.db.constants import TraceEventType

# ---------------------------------------------------------------------------
# Helpers: minimal Skill stand-in (no DB needed)
# ---------------------------------------------------------------------------


class _FakeSkill:
    def __init__(self, name: str) -> None:
        self.name = name
        self.display_name = name
        self.description = f"{name} skill"


# ---------------------------------------------------------------------------
# Test 1 — enum schema: _build_route_model carries the expected enum list
# ---------------------------------------------------------------------------


def test_route_model_schema_has_enum():
    from backend.agents.supervisor import _build_route_model

    persona_ids = ["calendar-api", "email-api"]
    RouteModel = _build_route_model(persona_ids)
    schema = RouteModel.model_json_schema()
    persona_id_schema = schema["properties"]["persona_id"]
    assert set(persona_id_schema["enum"]) == {"calendar-api", "email-api"}


# NOTE: the skill-selection closed-set Literal enum
# (`_build_skill_call_model`) and its dedicated output_validator/ModelRetry
# required-arg check were REMOVED — skills are now registered as real
# pydantic-ai tools (`Tool.from_schema`, one per skill), so the tool set is
# closed by construction and the model's own native tool-calling protocol is
# used instead of a hand-rolled structured-output selection call. The
# corresponding tests that used to live here (skill_call_model schema, skill
# selection retry, and the required-args test matrix) were removed along with
# the code they tested. See backend/tests/integration/test_multi_step_subagent.py
# for the new engine's test coverage, and backend/agents/groups/base.py.


# ---------------------------------------------------------------------------
# Test 2 — routing: invalid → valid emits output_validation_retry event
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_routing_invalid_then_valid_emits_retry_event():
    """FunctionModel returns an invalid skill name first, a valid one second.

    The output_validation_retry trace event must be emitted once.
    """
    from pydantic_ai import Agent, ToolOutput

    from backend.agents.supervisor import _build_route_model, _Clarify

    persona_ids = ["calendar-api", "email-api"]

    call_count = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_count[0] += 1
        if call_count[0] == 1:
            # First call — return an invalid skill name
            return ModelResponse(
                parts=[ToolCallPart(tool_name="route", args={"persona_id": "google_calendar"})]
            )
        # Second call — return a valid skill name
        return ModelResponse(
            parts=[ToolCallPart(tool_name="route", args={"persona_id": "calendar-api"})]
        )

    RouteModel = _build_route_model(persona_ids)
    output_type = [
        ToolOutput(RouteModel, name="route", strict=True),
        ToolOutput(_Clarify, name="clarify"),
    ]
    agent = Agent(FunctionModel(model_fn), output_type=output_type, retries=2)

    emitted: list[dict] = []

    def capture_write(audit_id, seq, event_type, actor, payload):
        emitted.append({"event_type": event_type, "seq": seq, "payload": payload})

    audit_id = uuid4()
    seq = [0]

    with (
        patch("backend.agents.llm.write_trace_event", side_effect=capture_write),
        # The LLM_STEP_MODELS row: a fire-and-forget insert on the app's real
        # engine that strands a connection when the loop closes.
        patch("backend.agents.llm.write_trace_event_streamed_as"),
    ):
        result = await run_agent_with_retry(
            agent,
            "Book a meeting",
            audit_event_id=audit_id,
            seq=seq,
            actor="supervisor",
            agent_purpose="route",
        )

    # Should have returned the valid skill
    assert result.output.persona_id == "calendar-api"

    # Exactly one output_validation_retry event should be emitted
    retry_events = [e for e in emitted if e["event_type"] == TraceEventType.OUTPUT_VALIDATION_RETRY]
    assert len(retry_events) == 1, f"Expected 1 retry event, got {len(retry_events)}: {emitted}"

    ev = retry_events[0]
    assert ev["payload"]["agent_purpose"] == "route"
    assert ev["payload"]["attempt"] == 1
    assert ev["payload"]["rejected"] == {"persona_id": "google_calendar"}
    fb = ev["payload"]["feedback"]
    assert "google_calendar" in fb or "calendar-api" in fb


# ---------------------------------------------------------------------------
# Test 4 — debug payload includes messages array with retry exchange
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_debug_payload_includes_messages_with_retry():
    """When debug_mode_ctx is set, LLM_RESPONSE_PAYLOAD includes a 'messages' array."""
    from pydantic_ai import Agent, ToolOutput

    from backend.agents.supervisor import _build_route_model, _Clarify

    persona_ids = ["calendar-api"]

    call_count = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_count[0] += 1
        if call_count[0] == 1:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="route", args={"persona_id": "wrong-group"})]
            )
        return ModelResponse(
            parts=[ToolCallPart(tool_name="route", args={"persona_id": "calendar-api"})]
        )

    RouteModel = _build_route_model(persona_ids)
    output_type = [
        ToolOutput(RouteModel, name="route", strict=True),
        ToolOutput(_Clarify, name="clarify"),
    ]
    agent = Agent(FunctionModel(model_fn), output_type=output_type, retries=2)

    emitted: list[dict] = []

    def capture_write(audit_id, seq, event_type, actor, payload):
        emitted.append({"event_type": event_type, "seq": seq, "payload": payload})

    audit_id = uuid4()
    seq = [0]

    token = debug_mode_ctx.set(True)
    try:
        with patch("backend.agents.llm.write_trace_event", side_effect=capture_write):
            await run_agent_with_retry(
                agent,
                "Book a meeting",
                audit_event_id=audit_id,
                seq=seq,
                actor="supervisor",
                agent_purpose="route",
            )
    finally:
        debug_mode_ctx.reset(token)

    # Find the LLM_RESPONSE_PAYLOAD event
    response_events = [e for e in emitted if e["event_type"] == TraceEventType.LLM_RESPONSE_PAYLOAD]
    assert len(response_events) >= 1

    payload = response_events[-1]["payload"]
    assert "messages" in payload, f"No 'messages' key in payload: {payload.keys()}"

    messages = payload["messages"]
    assert isinstance(messages, list)
    assert len(messages) > 0

    # Should contain a retry_feedback entry (since we had an invalid skill)
    kinds = [m.get("kind") for m in messages]
    assert "retry_feedback" in kinds, f"Expected retry_feedback in messages, got: {kinds}"

    # Should also contain tool_call entries
    assert "tool_call" in kinds, f"Expected tool_call in messages, got: {kinds}"


# ---------------------------------------------------------------------------
# Test 5 — _messages_to_debug helper produces correct structure
# ---------------------------------------------------------------------------


def test_messages_to_debug_structure():
    """_messages_to_debug converts all_messages() to the expected list format."""
    # Build a synthetic message list that mimics a retry scenario
    messages = [
        ModelRequest(parts=[UserPromptPart(content="Book a meeting")]),
        ModelResponse(
            parts=[ToolCallPart(tool_name="route", args={"persona_id": "google_calendar"})]
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="route",
                    content=[
                        {
                            "type": "literal_error",
                            "loc": ("persona_id",),
                            "msg": "Input should be 'calendar-api'",
                            "input": "google_calendar",
                        }
                    ],
                    tool_call_id="tc1",
                    outcome="retried",
                )
            ]
        ),
        ModelResponse(parts=[ToolCallPart(tool_name="route", args={"persona_id": "calendar-api"})]),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="route",
                    content="Final result processed.",
                    tool_call_id="tc2",
                )
            ]
        ),
    ]

    debug_msgs = _messages_to_debug(messages)

    assert len(debug_msgs) >= 4

    kinds = [m["kind"] for m in debug_msgs]
    assert "user" in kinds
    assert "tool_call" in kinds
    assert "retry_feedback" in kinds
    assert "tool_return" in kinds

    # User message
    user = next(m for m in debug_msgs if m["kind"] == "user")
    assert user["content"] == "Book a meeting"

    # Retry feedback
    retry = next(m for m in debug_msgs if m["kind"] == "retry_feedback")
    assert "Input should be 'calendar-api'" in retry["feedback"]

    # Final tool call (calendar-api)
    tool_calls = [m for m in debug_msgs if m["kind"] == "tool_call"]
    last_call = tool_calls[-1]
    assert last_call["tool_name"] == "route"
    assert last_call["args"] == {"persona_id": "calendar-api"}
