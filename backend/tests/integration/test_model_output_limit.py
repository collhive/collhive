"""A reply that ends on the model's output limit.

pydantic-ai raises ``UnexpectedModelBehavior("Model token limit (...) exceeded
before any response was generated ...")`` when a response has no usable parts
and ``finish_reason == 'length'`` (a reasoning model that spent the whole
output budget thinking). The engine treats it as a temporary model failure:
ONE retry on the same model, then the backup list; with nothing left the
exhausted ``LLMTransientError`` carries ``error_kind == "output_limit"`` (chat
answers it with the retryable ``model_output_limit`` code). Every other
``UnexpectedModelBehavior`` keeps its rules.

The exception here is the REAL one: a ``FunctionModel`` returns a truncated,
empty response and an unmodified pydantic-ai ``Agent`` raises it.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import (
    ContentFilterError,
    IncompleteToolCall,
    UnexpectedModelBehavior,
)
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ThinkingPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel

from backend.agents.llm import (
    Backup,
    LLMTransientError,
    _is_transient,
    _kind_of,
    is_output_limit,
    run_agent_with_retry_fallback,
)
from backend.constants import (
    ERROR_CODE_RETRYABLE,
    FAILURE_KIND_OUTPUT_LIMIT,
    MODEL_OUTPUT_LIMIT_DETAIL,
)
from backend.db.constants import ProviderKind, TraceEventType
from backend.providers.registry import _build_model


class _Script:
    """A ``FunctionModel`` playing one step per request: ``"length"`` (an
    empty reply cut by the token limit), ``"thinking"`` (only thinking,
    cut), ``"filter"`` (empty, content filter) or an answer."""

    def __init__(self, name: str, steps: list[str]) -> None:
        self.name = name
        self.steps = list(steps)
        self.requests = 0

    def model(self) -> FunctionModel:
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            step = self.steps[self.requests]
            self.requests += 1
            if step == "length":
                return ModelResponse(parts=[], finish_reason="length")
            if step == "thinking":
                return ModelResponse(parts=[ThinkingPart("hmm")], finish_reason="length")
            if step == "filter":
                return ModelResponse(parts=[], finish_reason="content_filter")
            return ModelResponse(parts=[TextPart(step)])

        return FunctionModel(fn, model_name=self.name)

    def backup(self) -> Backup:
        return Backup(name=self.name, model=self.model())


async def _real_exception(step: str) -> Exception:
    try:
        await Agent(_Script("m", [step]).model(), output_type=str).run("hi")
    except Exception as exc:  # noqa: BLE001
        return exc
    raise AssertionError("the run did not fail")


async def _run(primary: _Script, backups: list[Backup]) -> tuple[Any, list[tuple]]:
    writes: list[tuple] = []

    def _write(audit_event_id, sequence, event_type, actor, payload=None):
        writes.append((event_type, payload))

    def _write_step(audit_event_id, sequence, event_type, actor, payload, stream_payload):
        writes.append((event_type, payload))

    with (
        patch("backend.agents.llm.write_trace_event", side_effect=_write),
        patch("backend.agents.llm.write_trace_event_streamed_as", side_effect=_write_step),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
    ):
        try:
            result = await run_agent_with_retry_fallback(
                Agent(primary.model(), output_type=str),
                "hello",
                backups=backups,
                audit_event_id=uuid.uuid4(),
                seq=[0],
                actor="subagent",
            )
        except Exception as exc:  # noqa: BLE001 — the outcome is the assertion
            return exc, writes
    return result.output, writes


# ---------------------------------------------------------------------------
# The classifier, against the installed pydantic-ai's real exceptions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.unattributed_model_calls("classifier test: a bare Agent.run, outside a turn")
@pytest.mark.parametrize("step", ["length", "thinking"])
async def test_the_real_token_limit_stop_is_a_temporary_model_failure(step):
    exc = await _real_exception(step)
    assert type(exc) is UnexpectedModelBehavior
    assert "exceeded before any response was generated" in str(exc)  # the pinned text
    assert is_output_limit(exc)
    assert _is_transient(exc)
    assert _kind_of(exc) == FAILURE_KIND_OUTPUT_LIMIT


@pytest.mark.asyncio
@pytest.mark.unattributed_model_calls("classifier test: a bare Agent.run, outside a turn")
async def test_a_content_filter_stop_stays_non_retryable():
    exc = await _real_exception("filter")
    assert isinstance(exc, ContentFilterError)
    assert not is_output_limit(exc)
    assert not _is_transient(exc)
    assert _kind_of(exc) is None


def test_other_unexpected_model_behaviour_is_not_widened():
    for exc in (
        UnexpectedModelBehavior("Exceeded maximum retries (1) for output validation"),
        UnexpectedModelBehavior("Model token limit (100) exceeded while generating a tool call"),
        UnexpectedModelBehavior("Invalid response from openai chat completions endpoint"),
    ):
        assert not is_output_limit(exc), exc
        assert not _is_transient(exc), exc
    assert not is_output_limit(RuntimeError("exceeded before any response was generated"))


@pytest.mark.asyncio
@pytest.mark.unattributed_model_calls("classifier test: a bare Agent.run, outside a turn")
async def test_the_real_incomplete_tool_call_is_the_same_output_limit():
    """Pydantic-ai's IncompleteToolCall (the limit hit
    mid tool call), raised by a real run, classifies like the output limit."""
    from pydantic_ai.messages import ToolCallPart

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("t", '{"a": ')], finish_reason="length")

    agent = Agent(FunctionModel(fn, model_name="m"), output_type=str)

    @agent.tool_plain
    def t(a: int) -> str:
        return "x"

    with pytest.raises(IncompleteToolCall) as info:
        await agent.run("hi")
    exc = info.value
    assert is_output_limit(exc)
    assert _is_transient(exc)
    assert _kind_of(exc) == FAILURE_KIND_OUTPUT_LIMIT


@pytest.mark.asyncio
async def test_an_incomplete_tool_call_retries_once_then_walks_the_backups():
    from pydantic_ai.messages import ToolCallPart

    calls = {"primary": 0}

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls["primary"] += 1
        return ModelResponse(parts=[ToolCallPart("t", '{"a": ')], finish_reason="length")

    primary_model = FunctionModel(fn, model_name="primary")
    backup = _Script("backup", ["from backup"])
    agent = Agent(primary_model, output_type=str)

    @agent.tool_plain
    def t(a: int) -> str:
        return "x"

    writes: list[tuple] = []

    def _write(audit_event_id, sequence, event_type, actor, payload=None):
        writes.append((event_type, payload))

    with (
        patch("backend.agents.llm.write_trace_event", side_effect=_write),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
    ):
        result = await run_agent_with_retry_fallback(
            agent,
            "hello",
            backups=[backup.backup()],
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
        )
    assert result.output == "from backup"
    # Exactly one retry of the primary (pydantic-ai itself makes two requests
    # per run before it raises), then the backup.
    assert [t for t, _ in writes].count(TraceEventType.LLM_RETRYING) == 1
    (hop,) = [p for t, p in writes if t == TraceEventType.LLM_FALLBACK]
    assert hop["error_kind"] == "output_limit"


@pytest.mark.asyncio
async def test_exhausted_incomplete_tool_calls_end_as_the_output_limit_error():
    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        from pydantic_ai.messages import ToolCallPart

        return ModelResponse(parts=[ToolCallPart("t", '{"a": ')], finish_reason="length")

    agent = Agent(FunctionModel(fn, model_name="primary"), output_type=str)

    @agent.tool_plain
    def t(a: int) -> str:
        return "x"

    with (
        patch("backend.agents.llm.write_trace_event"),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
        pytest.raises(LLMTransientError) as info,
    ):
        await run_agent_with_retry_fallback(
            agent,
            "hello",
            backups=[],
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
        )
    assert info.value.error_kind == "output_limit"


@pytest.mark.asyncio
async def test_a_model_with_retries_off_gets_no_output_limit_retry_straight_to_backups():
    """max_retries=0 is the admin turning retries off;
    the output limit honours it (no retry), the backups take over."""
    from backend.providers.retry_policy import RetryPolicy, RetrySettings, tag_retry_policy

    primary = _Script("primary", ["length", "WRONG: retried"])
    backup = _Script("backup", ["from backup"])
    model = primary.model()
    tag_retry_policy(model, RetryPolicy(RetrySettings(max_retries=0)))

    class _Holder:
        def model(self) -> FunctionModel:
            return model

    out, writes = await _run(_Holder(), [backup.backup()])  # type: ignore[arg-type]
    assert out == "from backup"
    assert (primary.requests, backup.requests) == (1, 1)
    assert [t for t, _ in writes].count(TraceEventType.LLM_RETRYING) == 0


# ---------------------------------------------------------------------------
# One retry on the same model, then the backups; then the exhausted error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_retry_on_the_same_model_then_the_backup_answers():
    # The default retry budget (3): the output limit still spends only ONE retry.
    primary = _Script("primary", ["length", "length", "WRONG: a third attempt"])
    backup = _Script("backup", ["from backup"])
    out, writes = await _run(primary, [backup.backup()])
    assert out == "from backup"
    assert (primary.requests, backup.requests) == (2, 1)
    types = [t for t, _ in writes]
    assert types.count(TraceEventType.LLM_RETRYING) == 1
    (hop,) = [p for t, p in writes if t == TraceEventType.LLM_FALLBACK]
    assert (hop["from_model"], hop["to_model"], hop["error_kind"]) == (
        "primary",
        "backup",
        "output_limit",
    )
    assert hop["reason"] == "retry_exhausted"
    (step,) = [p for t, p in writes if t == TraceEventType.LLM_STEP_MODELS]
    by_name = {m["identifier"]: m for m in step["models"]}
    assert by_name["primary"]["failed"] is True
    assert by_name["primary"]["failure_kind"] == "output_limit"
    assert "failure_kind" not in by_name["backup"]


@pytest.mark.asyncio
async def test_no_backup_ends_on_the_output_limit_error_chat_answers_with_its_own_code():
    primary = _Script("primary", ["length", "length"])
    out, writes = await _run(primary, [])
    assert isinstance(out, LLMTransientError)
    assert out.error_kind == "output_limit"
    assert primary.requests == 2
    assert ERROR_CODE_RETRYABLE["model_output_limit"] is True
    assert (
        MODEL_OUTPUT_LIMIT_DETAIL == "The model ran out of room before it could answer. Try again."
    )
    (step,) = [p for t, p in writes if t == TraceEventType.LLM_STEP_MODELS]
    assert step["models"][0]["failure_kind"] == "output_limit"


@pytest.mark.asyncio
async def test_a_content_filter_stop_is_not_retried_or_moved_to_the_backup():
    primary = _Script("primary", ["filter"])
    backup = _Script("backup", ["WRONG"])
    out, _ = await _run(primary, [backup.backup()])
    assert isinstance(out, ContentFilterError)
    assert (primary.requests, backup.requests) == (1, 0)


# ---------------------------------------------------------------------------
# max_output_tokens -> max_tokens, on the model actually being called
# ---------------------------------------------------------------------------


def _wire_model(
    identifier: str, max_output_tokens: int | None, sent: list[dict]
) -> OpenAIChatModel:
    import json

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": identifier,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "ok"},
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    from openai import AsyncOpenAI
    from pydantic_ai.providers.openai import OpenAIProvider

    model = _build_model(
        identifier,
        ProviderKind.OPENAI_COMPATIBLE,
        "http://example.invalid/v1",
        "k",
        max_output_tokens=max_output_tokens,
    )
    # Same model class and settings as production; only the transport is a stub.
    stub = OpenAIChatModel(
        identifier,
        provider=OpenAIProvider(
            openai_client=AsyncOpenAI(
                base_url="http://example.invalid/v1",
                api_key="k",
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            )
        ),
        settings=model.settings,
    )
    return stub


@pytest.mark.asyncio
@pytest.mark.unattributed_model_calls("wire test: bare Agent.run on stubbed transports")
async def test_max_tokens_is_sent_when_set_and_omitted_when_empty_and_per_model():
    sent: list[dict] = []
    capped = _wire_model("capped", 4096, sent)
    uncapped = _wire_model("uncapped", None, sent)
    other = _wire_model("other", 777, sent)

    # An agent with its own settings (as the routing agents have) keeps the model's.
    await Agent(capped, model_settings={"temperature": 0}).run("hi")
    await Agent(uncapped).run("hi")
    await Agent(other).run("hi")
    # A backup run on another model: `model=` override on the same agent.
    await Agent(capped).run("hi", model=other)

    # pydantic-ai names the wire field per provider profile (OpenAI's own
    # `max_completion_tokens`; `max_tokens` for the others).
    def cap(body: dict) -> int | None:
        return body.get("max_completion_tokens", body.get("max_tokens"))

    assert cap(sent[0]) == 4096 and sent[0]["temperature"] == 0
    assert cap(sent[1]) is None
    assert cap(sent[2]) == 777
    assert cap(sent[3]) == 777  # the backup's own value, not the primary's 4096


def test_the_built_model_carries_the_cap_next_to_thinking():
    model = _build_model(
        "m",
        ProviderKind.OPENAI_COMPATIBLE,
        "http://example.invalid/v1",
        "k",
        thinking_level="low",
        max_output_tokens=2048,
    )
    assert model.settings == {"thinking": "low", "max_tokens": 2048}
    bare = _build_model("m", ProviderKind.OPENAI_COMPATIBLE, "http://example.invalid/v1", "k")
    assert bare.settings is None


# ---------------------------------------------------------------------------
# The title call keeps the model's own cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.unattributed_model_calls("wire test: bare Agent.run on stubbed transports")
async def test_the_title_call_sends_the_models_own_cap_else_64():
    from backend.constants import TITLE_MAX_TOKENS
    from backend.services._conversations_title_generator import title_model_settings

    def cap(body: dict) -> int | None:
        return body.get("max_completion_tokens", body.get("max_tokens"))

    sent: list[dict] = []
    capped = _wire_model("capped", 8000, sent)
    uncapped = _wire_model("uncapped", None, sent)
    await Agent(capped, model_settings=title_model_settings(capped, [])).run("hi")
    await Agent(uncapped, model_settings=title_model_settings(uncapped, [])).run("hi")
    # A capped backup keeps its own cap too: no agent-level 64 over it.
    await Agent(uncapped, model_settings=title_model_settings(uncapped, [capped])).run(
        "hi", model=capped
    )
    assert cap(sent[0]) == 8000
    assert cap(sent[1]) == TITLE_MAX_TOKENS == 64
    assert cap(sent[2]) == 8000
    assert sent[0]["temperature"] == 0.3
