"""The DEBUG ``llm_request_payload`` is built at the model wrapper from the messages and
parameters a model request actually carries - never from the agent's internals.

Hermetic: a real pydantic-ai ``Agent`` over a ``FunctionModel`` inside ``TrackedModel`` (the
wrapper the registry puts around every model), a real tool loop and a recorder of what the
model received.
"""

from __future__ import annotations

import json
from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic_ai import Agent, ModelRetry
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.activity.tracked_model import TrackedModel
from backend.admin_agent.scrub import REDACTED, scrub
from backend.agents.debug_payload import (
    SYSTEM_PROMPT_NONE,
    RequestCapture,
    build_request_payload,
    capture_requests,
    messages_to_debug,
)
from backend.agents.llm import debug_mode_ctx, run_agent_streaming, run_agent_with_retry
from backend.constants import TOOL_LOOP_AGENT_PURPOSE
from backend.db.constants import TraceEventType
from backend.providers.labels import ModelLabel

INSTRUCTIONS = "You are the finance persona. Be brief."
HISTORY = [
    ModelRequest(parts=[UserPromptPart(content="earlier question")]),
    ModelResponse(parts=[TextPart(content="earlier answer")]),
]


class _Received:
    """What the model was handed on each request."""

    def __init__(self) -> None:
        self.messages: list[list[ModelMessage]] = []
        self.tools: list[list] = []


def _loop_agent(received: _Received) -> Agent:
    step = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        received.messages.append(list(messages))
        received.tools.append(list(info.function_tools))
        step[0] += 1
        if step[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="lookup", args={"city": "Oslo"})])
        if step[0] == 2:
            return ModelResponse(parts=[ToolCallPart(tool_name="lookup", args={"city": "Rome"})])
        return ModelResponse(parts=[TextPart(content="final answer")])

    agent = Agent(TrackedModel(FunctionModel(model_fn)), instructions=INSTRUCTIONS)

    @agent.tool_plain
    def lookup(city: str) -> str:
        """Look a city up in the directory."""
        if city == "Oslo":
            raise ModelRetry("Oslo is not in the directory, try another city")
        return f"{city}: found"

    return agent


async def _run(agent: Agent, *, debug: bool, purpose: str = TOOL_LOOP_AGENT_PURPOSE):
    emitted: list[dict] = []

    def capture(audit_id, seq, event_type, actor, payload):
        emitted.append({"event_type": event_type, "seq": seq, "payload": payload})

    seq = [0]
    token = debug_mode_ctx.set(debug)
    try:
        with (
            patch("backend.agents.debug_payload.write_trace_event", side_effect=capture),
            patch("backend.agents.llm.write_trace_event", side_effect=capture),
            patch("backend.agents.llm.write_trace_event_streamed_as"),
        ):
            await run_agent_with_retry(
                agent,
                "what is in Oslo?",
                audit_event_id=uuid4(),
                seq=seq,
                actor="subagent",
                agent_purpose=purpose,
                message_history=HISTORY,
            )
    finally:
        debug_mode_ctx.reset(token)
    return [e for e in emitted if e["event_type"] == TraceEventType.LLM_REQUEST_PAYLOAD], seq


@pytest.mark.asyncio
async def test_each_model_request_of_a_tool_loop_has_its_own_payload_equal_to_what_it_received():
    received = _Received()
    payloads, seq = await _run(_loop_agent(received), debug=True)

    assert len(payloads) == 3 == len(received.messages)
    assert [p["payload"]["call_index"] for p in payloads] == [1, 2, 3]
    # The events are sequenced in the run's trace.
    assert [p["seq"] for p in payloads] == [0, 1, 2]

    for event, messages, tools in zip(payloads, received.messages, received.tools, strict=True):
        p = event["payload"]
        assert p["system_prompt"] == INSTRUCTIONS
        assert "system_prompt_missing" not in p
        assert p["agent_purpose"] == TOOL_LOOP_AGENT_PURPOSE
        assert p["actor"] == "subagent"
        assert p["final_answer"] is True
        assert p["role"] == "primary"
        # The tools: name, description and parameter schema as the model got them.
        assert p["tools"] == [
            {
                "name": t.name,
                "description": t.description,
                "parameters_json_schema": t.parameters_json_schema,
            }
            for t in tools
        ]
        assert p["tools"][0]["name"] == "lookup"
        assert p["tools"][0]["description"] == "Look a city up in the directory."
        assert p["tools"][0]["parameters_json_schema"]["properties"]["city"]["type"] == "string"
        # The messages: history, this message and the run's steps are exactly what was received.
        assert p["message"] == "what is in Oslo?"
        assert p["history"] == messages_to_debug(HISTORY)
        assert p["history"] + [{"kind": "user", "content": p["message"]}] + p[
            "after_message"
        ] == messages_to_debug(messages)

    # Call 2 follows the model's own call and a retry; call 3 a successful result.
    second = payloads[1]["payload"]["after_message"]
    assert second[0] == {"kind": "tool_call", "tool_name": "lookup", "args": {"city": "Oslo"}}
    assert second[1]["kind"] == "retry_feedback"
    assert second[1]["tool_name"] == "lookup"
    assert "Oslo is not in the directory" in second[1]["feedback"]
    third = payloads[2]["payload"]["after_message"]
    assert third[-2] == {"kind": "tool_call", "tool_name": "lookup", "args": {"city": "Rome"}}
    assert third[-1] == {"kind": "tool_return", "tool_name": "lookup", "content": "Rome: found"}

    sizes = payloads[0]["payload"]["sizes"]
    assert sizes["characters"] > len(INSTRUCTIONS)
    assert sizes["estimated_tokens"] > 0
    assert sizes["context_window"] is None and sizes["room_tokens"] is None
    json.dumps([p["payload"] for p in payloads])  # JSON-serialisable for the frame


@pytest.mark.asyncio
async def test_debug_off_emits_nothing():
    received = _Received()
    payloads, _ = await _run(_loop_agent(received), debug=False)
    assert payloads == []
    assert len(received.messages) == 3  # the run itself is untouched


@pytest.mark.asyncio
async def test_a_non_final_purpose_is_not_marked_as_the_final_answer():
    payloads, _ = await _run(_loop_agent(_Received()), debug=True, purpose="route")
    assert {p["payload"]["final_answer"] for p in payloads} == {False}


@pytest.mark.asyncio
async def test_streaming_calls_get_a_payload_too():
    async def stream_fn(messages, info: AgentInfo):
        yield "streamed answer"

    agent = Agent(TrackedModel(FunctionModel(stream_function=stream_fn)), instructions="STREAM")
    emitted: list[dict] = []
    token = debug_mode_ctx.set(True)
    try:
        with (
            patch(
                "backend.agents.debug_payload.write_trace_event",
                side_effect=lambda a, s, t, actor, payload: emitted.append(payload),
            ),
            patch("backend.agents.llm.write_trace_event"),
            patch("backend.agents.llm.write_trace_event_streamed_as"),
        ):
            await run_agent_streaming(
                agent,
                "hi",
                audit_event_id=uuid4(),
                seq=[0],
                actor="subagent",
                agent_purpose="synthesise",
                message_history=HISTORY,
            )
    finally:
        debug_mode_ctx.reset(token)
    assert len(emitted) == 1
    assert emitted[0]["system_prompt"] == "STREAM"
    assert emitted[0]["message"] == "hi"
    assert emitted[0]["history"] == messages_to_debug(HISTORY)
    assert emitted[0]["final_answer"] is True


def _capture(history: list[ModelMessage] | None = None, **kw) -> RequestCapture:
    history = history or []
    return RequestCapture(
        audit_event_id=uuid4(),
        seq=[0],
        actor="a",
        agent_purpose="p",
        history=history,
        history_part_ids=frozenset(id(p) for m in history for p in m.parts),
        **kw,
    )


def _params():
    from pydantic_ai.models import ModelRequestParameters

    return ModelRequestParameters()


def test_no_system_prompt_is_marked_not_shown_as_empty():
    messages = [ModelRequest(parts=[UserPromptPart(content="hi")])]
    payload = build_request_payload(
        messages, _params(), _capture(), model=None, label=ModelLabel("M", "m-1")
    )
    assert payload["system_prompt"] is None
    assert payload["system_prompt_missing"] == SYSTEM_PROMPT_NONE


def test_system_prompt_parts_and_instructions_are_both_read():
    messages = [
        ModelRequest(
            parts=[SystemPromptPart(content="SYS"), UserPromptPart(content="hi")],
            instructions="INSTR",
        )
    ]
    payload = build_request_payload(
        messages, _params(), _capture(), model=None, label=ModelLabel("M", "m-1")
    )
    assert payload["system_prompt"] == "SYS\n\nINSTR"
    assert payload["history"] == []  # a system prompt part is not a history entry
    assert payload["message"] == "hi"


def test_sizes_carry_the_models_room_when_it_is_known():
    messages = [ModelRequest(parts=[UserPromptPart(content="x" * 400)], instructions="y" * 400)]
    label = ModelLabel("M", "m-1", context_window=1000, max_output_tokens=100)
    payload = build_request_payload(messages, _params(), _capture(), model=None, label=label)
    sizes = payload["sizes"]
    assert sizes["characters"] == 800
    assert sizes["estimated_tokens"] == 200  # 4 characters per token by default
    assert sizes["context_window"] == 1000
    assert sizes["room_tokens"] == 1000 - 200 - 100


def test_a_backup_and_a_regeneration_are_labelled_by_their_role():
    messages = [ModelRequest(parts=[UserPromptPart(content="hi")])]
    capture = _capture(role="backup", backup_position=2)
    capture.calls = 1
    payload = build_request_payload(
        messages, _params(), capture, model=None, label=ModelLabel("B", "b-1")
    )
    assert payload["role"] == "backup"
    assert payload["backup_position"] == 2
    assert payload["model_display_name"] == "B"


def test_an_open_capture_is_closed_again():
    from backend.agents.debug_payload import request_capture_ctx

    with capture_requests(_capture()):
        assert request_capture_ctx.get() is not None
    assert request_capture_ctx.get() is None


def test_studio_assistant_scrubbing_covers_the_new_payload_shape():
    """A secret the admin typed must not survive in the system prompt, history, this message,
    the run's own steps or a tool's description/schema of a request payload."""
    secret = "sk-live-0123456789abcdef"
    messages = [
        ModelRequest(parts=[UserPromptPart(content=f"my key is {secret}")]),
        ModelResponse(parts=[ToolCallPart(tool_name="set_key", args={"value": secret})]),
        ModelRequest(
            parts=[UserPromptPart(content=f"use {secret} now")], instructions=f"I {secret}"
        ),
        ModelResponse(parts=[ToolCallPart(tool_name="set_key", args=f'{{"value": "{secret}"}}')]),
    ]
    capture = _capture(messages[:2])
    payload = build_request_payload(
        messages, _params(), capture, model=None, label=ModelLabel("M", "m-1")
    )
    payload["tools"] = [
        {"name": "t", "description": f"d {secret}", "parameters_json_schema": {"x": secret}}
    ]
    assert secret in json.dumps(payload)
    event = {"event_type": "llm_request_payload", "payload": payload}
    scrubbed = scrub(event, [secret], truncated_at=500)
    assert secret not in json.dumps(scrubbed)
    assert REDACTED in json.dumps(scrubbed)
    assert scrubbed["payload"]["message"] == f"use {REDACTED} now"
    assert scrubbed["payload"]["system_prompt"] == f"I {REDACTED}"


@pytest.mark.asyncio
async def test_the_request_payload_is_never_persisted():
    """The stream-only rule (``backend.telemetry.writer``): the event reaches the stream
    callback and no ``audit_trace_events`` insert is scheduled for it."""
    from backend.telemetry import writer

    streamed: list = []

    async def cb(event_type, sequence, actor, payload, ts=None):
        streamed.append(event_type)

    token = writer._trace_stream_cb.set(cb)
    try:
        with patch.object(writer, "_insert_trace_event") as insert:
            writer.write_trace_event(uuid4(), 0, TraceEventType.LLM_REQUEST_PAYLOAD, "a", {"p": 1})
            import asyncio

            await asyncio.sleep(0)
        insert.assert_not_called()
    finally:
        writer._trace_stream_cb.reset(token)
    assert streamed == [TraceEventType.LLM_REQUEST_PAYLOAD]


async def _payloads_of(agent: Agent, history, *, runner=run_agent_with_retry, **kw) -> list[dict]:
    emitted: list[dict] = []
    token = debug_mode_ctx.set(True)
    try:
        with (
            patch(
                "backend.agents.debug_payload.write_trace_event",
                side_effect=lambda a, s, t, actor, payload: emitted.append(payload),
            ),
            patch("backend.agents.llm.write_trace_event"),
            patch("backend.agents.llm.write_trace_event_streamed_as"),
        ):
            await runner(
                agent,
                "NEW PROMPT",
                audit_event_id=uuid4(),
                seq=[0],
                actor="subagent",
                agent_purpose=TOOL_LOOP_AGENT_PURPOSE,
                message_history=history,
                **kw,
            )
    finally:
        debug_mode_ctx.reset(token)
    return emitted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "history",
    [
        # A failed earlier turn left its prompt unanswered at the end of the history.
        [
            ModelRequest(parts=[UserPromptPart(content="q1")]),
            ModelResponse(parts=[TextPart(content="a1")]),
            ModelRequest(parts=[UserPromptPart(content="PREVIOUS FAILED PROMPT")]),
        ],
        # A history fit that kept nothing but a summary.
        [ModelRequest(parts=[UserPromptPart(content="SUMMARY OF EARLIER MESSAGES")])],
    ],
)
async def test_a_history_ending_in_an_unanswered_prompt_still_splits_at_the_runs_own_prompt(
    history,
):
    """pydantic-ai merges the run's prompt into that last request; the payload splits it."""
    received = _Received()
    payloads = await _payloads_of(_loop_agent(received), history)
    assert len(payloads) == 3
    last_old = messages_to_debug(history)
    for p in payloads:
        assert p["history"] == last_old
        assert p["message"] == "NEW PROMPT"  # once, not also in the history
    assert payloads[0]["after_message"] == []
    assert [e["kind"] for e in payloads[1]["after_message"]][:2] == ["tool_call", "retry_feedback"]
    assert payloads[2]["after_message"][-1]["kind"] == "tool_return"


@pytest.mark.asyncio
async def test_a_tool_result_is_shown_as_the_provider_got_it_not_as_a_python_repr():
    step = [0]

    def model_fn(messages, info):
        step[0] += 1
        if step[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="info", args={})])
        return ModelResponse(parts=[TextPart(content="ok")])

    agent = Agent(TrackedModel(FunctionModel(model_fn)), instructions="I")

    @agent.tool_plain
    def info() -> dict:
        """Return a dict."""
        return {"city": "Oslo", "ok": True}

    payloads = await _payloads_of(agent, HISTORY)
    result = payloads[1]["after_message"][-1]
    assert result["kind"] == "tool_return"
    assert result["content"] == '{"city":"Oslo","ok":true}'
    assert "True" not in result["content"]


@pytest.mark.asyncio
async def test_a_backup_models_calls_carry_the_backup_role_and_position():
    from pydantic_ai.exceptions import ModelHTTPError

    from backend.agents.llm import Backup, run_agent_with_retry_fallback

    def failing(messages, info):
        raise ModelHTTPError(status_code=401, model_name="primary", body="no")

    def working(messages, info):
        return ModelResponse(parts=[TextPart(content="from the backup")])

    agent = Agent(TrackedModel(FunctionModel(failing)), instructions="I")
    backup_model = TrackedModel(FunctionModel(working))
    payloads = await _payloads_of(
        agent,
        HISTORY,
        runner=run_agent_with_retry_fallback,
        backups=[Backup(name="Backup One", model=backup_model)],
    )
    assert [(p["role"], p.get("backup_position")) for p in payloads] == [
        ("primary", None),
        ("backup", 1),
    ]
    assert [p["call_index"] for p in payloads] == [1, 1]  # a backup's run counts from 1
