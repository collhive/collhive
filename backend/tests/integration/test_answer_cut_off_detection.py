"""A final answer cut off by the model's output limit after some text
pydantic-ai's normalised ``ModelResponse.finish_reason ==
'length'``, read on every path that writes a final answer.

The providers here are REAL: an OpenAI-compatible chat model over a scripted
transport (``backend/tests/fixtures/cut_off_wire.py``) answering JSON or SSE
with ``finish_reason: length`` and text, so the SDK, pydantic-ai's mapping and
the engine's own code all run. ``FunctionModel`` covers the tool loop.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.agents.llm import (
    Backup,
    CutOff,
    FinalTextStreamer,
    _text_chunk_cb,
    cut_off_of,
    run_agent_streaming_fallback,
    run_agent_with_retry_fallback,
    watch_cut_off,
)
from backend.db.constants import TraceEventType
from backend.tests.fixtures.cut_off_wire import Reply, wire_model

pytestmark = [
    pytest.mark.unattributed_model_calls("wire test: bare Agent runs on stubbed transports"),
    pytest.mark.usefixtures("one_retry_test_doubles"),
]


class _Rows:
    def __init__(self) -> None:
        self.rows: list[tuple[TraceEventType, dict]] = []

    def __enter__(self) -> _Rows:
        def _write(audit_event_id, sequence, event_type, actor, payload=None):
            self.rows.append((event_type, payload))

        def _step(audit_event_id, sequence, event_type, actor, payload, stream_payload):
            self.rows.append((event_type, payload))

        self._patches = [
            patch("backend.agents.llm.write_trace_event", side_effect=_write),
            patch("backend.agents.llm.write_trace_event_streamed_as", side_effect=_step),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc) -> None:
        for p in self._patches:
            p.stop()

    def cut_off_rows(self) -> list[dict]:
        return [p for t, p in self.rows if t == TraceEventType.ANSWER_CUT_OFF]


async def _run(model, *, purpose="tool_loop", streamer=False, backups=()):
    chunks: list[str] = []

    async def cb(chunk: str) -> None:
        chunks.append(chunk)

    token = _text_chunk_cb.set(cb)
    try:
        with _Rows() as rows, watch_cut_off() as watch:
            result = await run_agent_with_retry_fallback(
                Agent(model, output_type=str),
                "hi",
                backups=list(backups),
                audit_event_id=uuid.uuid4(),
                seq=[0],
                actor="subagent",
                agent_purpose=purpose,
                text_streamer=FinalTextStreamer.for_turn() if streamer else None,
            )
    finally:
        _text_chunk_cb.reset(token)
    return result, watch.info, rows, chunks


# --- the non-streaming and event-handler runs, on the wire --------------------------


@pytest.mark.parametrize("streamer", [False, True], ids=["plain run", "event stream handler"])
@pytest.mark.asyncio
async def test_length_with_text_is_detected_and_the_partial_is_the_output(streamer):
    sent: list[dict] = []
    model = wire_model("m1", [Reply("The quick brown fox", "length", 42)], sent)
    result, info, rows, chunks = await _run(model, streamer=streamer)
    assert result.output == "The quick brown fox"
    assert info == CutOff(model_name="m1", output_tokens=42)
    assert bool(sent[0].get("stream")) is streamer
    # One trace row: model, output tokens, purpose.
    [row] = rows.cut_off_rows()
    assert (row["model"], row["output_tokens"], row["purpose"]) == ("m1", 42, "tool_loop")
    assert row["model_display_name"] == "m1"
    if streamer:
        assert "".join(chunks) == "The quick brown fox"


@pytest.mark.asyncio
async def test_a_normal_stop_is_not_cut_off():
    model = wire_model("m1", [Reply("All done.", "stop")], [])
    _, info, rows, _ = await _run(model)
    assert info is None
    assert rows.cut_off_rows() == []


@pytest.mark.asyncio
async def test_an_empty_length_reply_stays_the_cut_off_path():
    """No text before the limit: pydantic-ai raises, the retry policy retries it — never
    reported as a cut-off answer."""
    sent: list[dict] = []
    model = wire_model("m1", [Reply("", "length")], sent)
    with _Rows() as rows, watch_cut_off() as watch:
        with pytest.raises(Exception) as caught:  # noqa: PT011 — LLMTransientError
            await run_agent_with_retry_fallback(
                Agent(model, output_type=str),
                "hi",
                audit_event_id=uuid.uuid4(),
                seq=[0],
                actor="subagent",
                agent_purpose="tool_loop",
            )
    assert getattr(caught.value, "error_kind", None) == "output_limit"
    assert watch.info is None
    assert rows.cut_off_rows() == []


@pytest.mark.parametrize("purpose", ["title_generation", "route", "policy_guard"])
@pytest.mark.asyncio
async def test_only_a_final_answer_purpose_counts(purpose):
    model = wire_model("m1", [Reply("Half a title", "length")], [])
    _, info, rows, _ = await _run(model, purpose=purpose)
    assert info is None
    assert rows.cut_off_rows() == []


# --- the streaming run (the tools-free synthesis, the Continue call) ------------------


@pytest.mark.parametrize("purpose", ["synthesise", "tool_loop"])
@pytest.mark.asyncio
async def test_the_streamed_run_detects_it(purpose):
    sent: list[dict] = []
    model = wire_model("m1", [Reply("Streamed cut text", "length", 9)], sent)
    chunks: list[str] = []

    async def cb(chunk: str) -> None:
        chunks.append(chunk)

    token = _text_chunk_cb.set(cb)
    try:
        with _Rows() as rows, watch_cut_off() as watch:
            out = await run_agent_streaming_fallback(
                Agent(model, output_type=str),
                "hi",
                audit_event_id=uuid.uuid4(),
                seq=[0],
                actor="subagent",
                agent_purpose=purpose,
            )
    finally:
        _text_chunk_cb.reset(token)
    assert sent[0]["stream"] is True
    assert out == "Streamed cut text" == "".join(chunks)
    assert watch.info == CutOff(model_name="m1", output_tokens=9)
    assert len(rows.cut_off_rows()) == 1


@pytest.mark.asyncio
async def test_a_regeneration_that_ends_cut_off_is_detected():
    """The first stream drops after text, the answer is regenerated once
    — and the regeneration ends on the limit. The LAST call decides."""
    sent: list[dict] = []
    model = wire_model("m1", ["drop", Reply("Regenerated but cut", "length", 5)], sent)

    async def cb(chunk: str) -> None:
        pass

    async def reset(reason: str, which: str) -> None:
        pass

    from backend.agents.llm import _stream_reset_cb

    t1, t2 = _text_chunk_cb.set(cb), _stream_reset_cb.set(reset)
    try:
        with _Rows() as rows, watch_cut_off() as watch:
            out = await run_agent_streaming_fallback(
                Agent(model, output_type=str),
                "hi",
                audit_event_id=uuid.uuid4(),
                seq=[0],
                actor="subagent",
                agent_purpose="synthesise",
            )
    finally:
        _text_chunk_cb.reset(t1)
        _stream_reset_cb.reset(t2)
    assert out == "Regenerated but cut"
    assert len(sent) == 2
    assert watch.info is not None and watch.info.output_tokens == 5
    assert any(t == TraceEventType.LLM_STREAM_REGENERATED for t, _ in rows.rows)


@pytest.mark.asyncio
async def test_a_later_normal_answer_replaces_an_earlier_cut_off_one_in_the_same_watch():
    cut = wire_model("m1", [Reply("cut", "length")], [])
    ok = wire_model("m2", [Reply("fine", "stop")], [])
    with _Rows(), watch_cut_off() as watch:
        for model in (cut, ok):
            await run_agent_with_retry_fallback(
                Agent(model, output_type=str),
                "hi",
                audit_event_id=uuid.uuid4(),
                seq=[0],
                actor="subagent",
                agent_purpose="tool_loop",
            )
    assert watch.info is None


# --- the tool loop's final text, and a backup that wrote it ---------------------------


@pytest.mark.asyncio
async def test_the_tool_loops_final_text_cut_off_after_a_tool_call_is_detected():
    calls = {"n": 0}

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls["n"] += 1
        if calls["n"] == 1:
            return ModelResponse(parts=[ToolCallPart("lookup", {})])
        return ModelResponse(parts=[TextPart("It says the")], finish_reason="length")

    agent = Agent(FunctionModel(fn, model_name="loop"), output_type=str)

    @agent.tool_plain
    def lookup() -> str:
        return "data"

    with _Rows() as rows, watch_cut_off() as watch:
        result = await run_agent_with_retry_fallback(
            agent,
            "hi",
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
            agent_purpose="tool_loop",
        )
    assert result.output == "It says the"
    assert watch.info is not None and watch.info.model_name == "loop"
    assert len(rows.cut_off_rows()) == 1


@pytest.mark.asyncio
async def test_a_backup_that_writes_the_cut_off_answer_is_the_model_named():
    primary = wire_model("primary", [Reply("", "length")], [])
    backup = Backup(
        name="backup", model=wire_model("backup", [Reply("Cut by backup", "length")], [])
    )
    with patch("backend.agents.llm.random.uniform", return_value=0.001):
        result, info, _rows, _ = await _run(primary, backups=[backup])
    assert result.output == "Cut by backup"
    assert info is not None and info.model_name == "backup"


# --- the classifier ----------------------------------------------------------------


def test_cut_off_of_reads_the_normalised_finish_reason_only():
    text = [TextPart("abc")]
    assert cut_off_of([ModelResponse(parts=text, finish_reason="length")]) is not None
    for reason in ("stop", "content_filter", "tool_call", "error", None):
        assert cut_off_of([ModelResponse(parts=text, finish_reason=reason)]) is None
    # Blank text, a tool call, or nothing at all: not a cut-off ANSWER.
    assert cut_off_of([ModelResponse(parts=[TextPart("  \n")], finish_reason="length")]) is None
    assert (
        cut_off_of([ModelResponse(parts=[ToolCallPart("t", {})], finish_reason="length")]) is None
    )
    assert cut_off_of([]) is None


@pytest.mark.asyncio
async def test_the_installed_pydantic_ai_returns_a_length_text_reply_as_success():
    """The premise of the cut-off detection, pinned against the real library: a length stop WITH
    text is a successful run (no exception), the one WITHOUT raises."""

    def cut(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart("half")], finish_reason="length")

    def empty(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[], finish_reason="length")

    result = await Agent(FunctionModel(cut), output_type=str).run("hi")
    assert result.output == "half"
    assert cut_off_of(result.all_messages()) is not None
    with pytest.raises(UnexpectedModelBehavior):
        await Agent(FunctionModel(empty), output_type=str).run("hi")


# --- the two kinds ---------------------------------------------------


def _anthropic_model(stop_reason: str, *, stream: bool = False):
    """A real ``AnthropicModel`` over a scripted transport answering one text
    reply with the given raw ``stop_reason``."""

    import httpx2 as httpx
    from anthropic import AsyncAnthropic
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.anthropic import AnthropicProvider

    def handler(request: httpx.Request) -> httpx.Response:
        body = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-test",
            "content": [{"type": "text", "text": "Half of the"}],
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 3, "output_tokens": 9},
        }
        return httpx.Response(200, json=body)

    client = AsyncAnthropic(
        api_key="k",
        base_url="http://example.invalid",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return AnthropicModel("claude-test", provider=AnthropicProvider(anthropic_client=client))


@pytest.mark.parametrize(
    ("stop_reason", "reason"),
    [("max_tokens", "length"), ("model_context_window_exceeded", "context_window")],
)
@pytest.mark.asyncio
async def test_anthropic_max_tokens_is_length_and_a_context_window_stop_is_its_own_kind(
    stop_reason, reason
):
    """Both raw stop reasons map to pydantic-ai's ``length``; the raw one in
    ``provider_details`` tells them apart."""
    result, info, rows, _ = await _run(_anthropic_model(stop_reason))
    assert result.output == "Half of the"
    assert info is not None and info.reason == reason
    [row] = rows.cut_off_rows()
    assert row["reason"] == reason


def test_cut_off_of_reads_the_raw_reason_for_the_kind():
    parts = [TextPart("abc")]
    for raw, kind in (
        ("model_context_window_exceeded", "context_window"),
        ("max_tokens", "length"),
        ("length", "length"),
        (None, "length"),
    ):
        details = {"finish_reason": raw} if raw else None
        response = ModelResponse(parts=parts, finish_reason="length", provider_details=details)
        assert cut_off_of([response]).reason == kind
