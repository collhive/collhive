"""Pin how an output-validation retry shows up in our code.

pydantic-ai 2.60 deprecated ``RetryPromptPart`` in favour of
``ToolReturnPart(outcome='retried')`` / ``RetryFeedbackPart``. These tests run a
REAL agent through a retry (FunctionModel, no network) and assert what WE
surface -- the ``output_validation_retry`` trace event, the debug message list
and ``_history_to_readable`` -- so a library change that stops emitting the old
part cannot silently stop those rows.
"""

import warnings
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic import BaseModel
from pydantic_ai import Agent, ModelRetry, ToolOutput
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.agents.llm import (
    _history_to_readable,
    _messages_to_debug,
    debug_mode_ctx,
    run_agent_with_retry,
)
from backend.db.constants import TraceEventType


class _Answer(BaseModel):
    value: int


def _agent() -> Agent:
    calls = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls[0] += 1
        args = {"value": "not-an-int"} if calls[0] == 1 else {"value": 7}
        return ModelResponse(parts=[ToolCallPart(tool_name="answer", args=args)])

    return Agent(
        FunctionModel(model_fn),
        output_type=[ToolOutput(_Answer, name="answer")],
        retries=2,
    )


async def _run(agent: Agent, purpose: str = "route"):
    emitted: list[dict] = []

    def capture(audit_id, seq, event_type, actor, payload):
        emitted.append({"event_type": event_type, "payload": payload})

    seq = [0]
    token = debug_mode_ctx.set(True)
    try:
        # Both writers: ``run_agent_with_retry`` also writes its LLM_STEP_MODELS row
        # through ``write_trace_event_streamed_as``, a fire-and-forget insert on the
        # app's real engine that strands a connection when the loop closes.
        with (
            patch("backend.agents.llm.write_trace_event", side_effect=capture),
            patch("backend.agents.llm.write_trace_event_streamed_as"),
        ):
            result = await run_agent_with_retry(
                agent, "q", audit_event_id=uuid4(), seq=seq, actor="t", agent_purpose=purpose
            )
    finally:
        debug_mode_ctx.reset(token)
    return result, emitted


@pytest.mark.asyncio
async def test_schema_failure_retry_emits_event_with_feedback_and_rejected():
    result, emitted = await _run(_agent())
    assert result.output.value == 7
    ev = [e for e in emitted if e["event_type"] == TraceEventType.OUTPUT_VALIDATION_RETRY]
    assert len(ev) == 1
    p = ev[0]["payload"]
    assert p["attempt"] == 1
    assert p["rejected"] == {"value": "not-an-int"}
    assert "value" in p["feedback"]  # the field-error loc/msg


@pytest.mark.asyncio
async def test_output_validator_modelretry_emits_event_with_its_text():
    calls = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls[0] += 1
        return ModelResponse(parts=[ToolCallPart(tool_name="answer", args={"value": calls[0]})])

    agent = Agent(
        FunctionModel(model_fn), output_type=[ToolOutput(_Answer, name="answer")], retries=2
    )

    @agent.output_validator
    def _v(out: _Answer) -> _Answer:
        if out.value < 2:
            raise ModelRetry("pick a bigger number")
        return out

    result, emitted = await _run(agent)
    assert result.output.value == 2
    ev = [e for e in emitted if e["event_type"] == TraceEventType.OUTPUT_VALIDATION_RETRY]
    assert len(ev) == 1
    assert ev[0]["payload"]["feedback"] == "pick a bigger number"
    assert ev[0]["payload"]["rejected"] == {"value": 1}


@pytest.mark.asyncio
async def test_tool_loop_retry_event_is_redacted():
    from backend.constants import TOOL_LOOP_AGENT_PURPOSE

    _, emitted = await _run(_agent(), purpose=TOOL_LOOP_AGENT_PURPOSE)
    ev = [e for e in emitted if e["event_type"] == TraceEventType.OUTPUT_VALIDATION_RETRY]
    assert len(ev) == 1
    assert ev[0]["payload"]["rejected"] == {}
    assert "not-an-int" not in ev[0]["payload"]["feedback"]


@pytest.mark.asyncio
async def test_debug_messages_show_retry_feedback_from_a_real_run():
    result, _ = await _run(_agent())
    kinds = [m["kind"] for m in _messages_to_debug(result.all_messages())]
    assert "retry_feedback" in kinds
    fb = next(m for m in _messages_to_debug(result.all_messages()) if m["kind"] == "retry_feedback")
    assert "value" in fb["feedback"]


@pytest.mark.asyncio
async def test_history_to_readable_shows_retry_feedback_from_a_real_run():
    result, _ = await _run(_agent())
    readable = _history_to_readable(result.all_messages())
    joined = "\n".join(m["content"] for m in readable)
    # The retry prompt's field error text is part of the readable history.
    assert "value" in joined and "Input should be a valid integer" in joined


def _legacy_history() -> list:
    # Built the way 2.55 stored it. Constructing the deprecated part warns on 2.60+.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        retry = RetryPromptPart(content="fix the value", tool_name="answer")
    return [
        ModelRequest(parts=[UserPromptPart(content="hello")]),
        ModelResponse(parts=[ToolCallPart(tool_name="answer", args={"value": "x"})]),
        ModelRequest(parts=[retry]),
    ]


def test_stored_retry_prompt_history_still_reads():
    """A history stored by pydantic-ai 2.55 (``retry-prompt`` parts) keeps
    loading and reading on 2.60+. The fixture was produced by 2.55's own
    ``ModelMessagesTypeAdapter.dump_json`` (a schema-failure retry with list
    content, a tool-less retry, a final return) - never regenerate it here."""
    raw = (
        Path(__file__).parents[1] / "fixtures" / "pydantic_ai_2_55_retry_history.json"
    ).read_text()
    assert raw.count('"retry-prompt"') == 2
    back = ModelMessagesTypeAdapter.validate_json(raw)

    readable = _history_to_readable(back)
    joined = "\n".join(m["content"] for m in readable)
    assert "Input should be a valid integer" in joined  # the tool retry's list content
    assert "Please include your response in a tool call." in joined  # the tool-less retry

    feedback = [m for m in _messages_to_debug(back) if m["kind"] == "retry_feedback"]
    assert len(feedback) == 2
    assert "Input should be a valid integer" in feedback[0]["feedback"]
    assert feedback[0]["tool_name"] == "answer"
    assert feedback[1]["feedback"] == "Please include your response in a tool call."
    assert [m["kind"] for m in _messages_to_debug(back)][-1] == "tool_return"


def test_in_memory_retry_prompt_part_still_handled():
    """The deprecated class (until v3) is still recognised if built in memory."""
    hist = _legacy_history()
    assert _history_to_readable(hist)[-1] == {"role": "user", "content": "fix the value"}
    dbg = _messages_to_debug(hist)
    assert {"kind": "retry_feedback", "feedback": "fix the value", "tool_name": "answer"} in dbg


@pytest.mark.asyncio
async def test_toolless_retry_feedback_emits_event():
    """A response that answers no tool call (plain text where an output tool is
    required) is a retry too (RetryFeedbackPart on 2.60+)."""
    calls = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls[0] += 1
        if calls[0] == 1:
            return ModelResponse(parts=[TextPart("no tool here")])
        return ModelResponse(parts=[ToolCallPart(tool_name="answer", args={"value": 1})])

    agent = Agent(
        FunctionModel(model_fn), output_type=[ToolOutput(_Answer, name="answer")], retries=2
    )
    result, emitted = await _run(agent)
    assert result.output.value == 1
    ev = [e for e in emitted if e["event_type"] == TraceEventType.OUTPUT_VALIDATION_RETRY]
    assert len(ev) == 1
    assert ev[0]["payload"]["attempt"] == 1
    assert ev[0]["payload"]["feedback"]
    kinds = [m["kind"] for m in _messages_to_debug(result.all_messages())]
    assert "retry_feedback" in kinds
