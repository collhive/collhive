"""ONE retry budget per model call, shared by the
provider client's transport and the engine's run loop.

Real models built by ``_build_model`` (with their own retry settings and
their retrying transport) run through ``backend.agents.llm``'s wrappers
against the scripted wire (``backend/tests/fixtures/llm_wire.py``). Every
trace row the engine writes is captured; the transport's waits are recorded
(``waits``), the loop's are zero (``random.uniform`` patched) unless a test
says otherwise.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.agents.llm import (
    Backup,
    LLMTransientError,
    _text_chunk_cb,
    run_agent_streaming,
    run_agent_with_retry,
    run_agent_with_retry_fallback,
)
from backend.api.chat import _recovery_frame
from backend.constants import llm_transient_detail
from backend.db.constants import ProviderKind, RetryWaitStrategy, TraceEventType
from backend.providers.registry import _NO_HTTP_CLIENT_KINDS, _build_model
from backend.providers.retry_policy import (
    RetryPolicy,
    RetrySettings,
    retry_policy_of,
    tag_retry_policy,
)
from backend.tests.fixtures.llm_wire import ERROR, URL, completion
from backend.tests.fixtures.provider_kinds import sdk_base_url_env_cleared  # noqa: F401

pytestmark = pytest.mark.usefixtures("sdk_base_url_env_cleared")

# OpenRouter's in-stream / in-body error: a 200 whose body is {"error": …}
# — the transport sees a 200 and passes it; the engine loop retries.
IN_BODY_ERROR = {"error": {"code": 502, "message": "Upstream overloaded"}}


def _model(kind: str = "openai_compatible", name: str = "some-model", **settings):
    model_id = "openai/gpt-4o" if kind in ("openrouter", "vercel") else name
    return _build_model(
        model_id, ProviderKind(kind), URL, "sk-dummy", retry_settings=RetrySettings(**settings)
    )


class _Rows:
    """Every trace row the engine writes, in order."""

    def __init__(self) -> None:
        self.all: list[tuple[TraceEventType, dict | None]] = []

    def write(self, audit_event_id, sequence, event_type, actor, payload=None):
        self.all.append((event_type, payload))

    def write_step(self, audit_event_id, sequence, event_type, actor, payload, stream_payload):
        self.all.append((event_type, payload))

    def of(self, event_type: TraceEventType) -> list[dict]:
        return [p for t, p in self.all if t == event_type]


@pytest.fixture
def rows():
    r = _Rows()
    with (
        patch("backend.agents.llm.write_trace_event", side_effect=r.write),
        patch("backend.agents.llm.write_trace_event_streamed_as", side_effect=r.write_step),
        patch("random.uniform", return_value=0.0),
    ):
        yield r


def _trace() -> dict[str, Any]:
    return {"audit_event_id": uuid4(), "seq": [0], "actor": "subagent", "agent_purpose": "route"}


# ---------------------------------------------------------------------------
# One budget across both levels
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_transport_retries_leave_one_loop_retry(wire, waits, rows):
    """``max_retries=3``: 429 and 503 are re-sent by the transport (2 of
    the budget), the third request's 200 carries an in-body error the loop
    re-runs (the 3rd), the fourth answers — 4 requests, no more."""
    wire.script(
        (429, ERROR, {"retry-after": "1"}),
        (503, ERROR, None),
        (200, IN_BODY_ERROR, None),
        (200, completion("fine"), None),
    )
    model = _model(max_retries=3, wait_strategy=RetryWaitStrategy.FIXED, fixed_wait_seconds=2)
    result = await run_agent_with_retry(Agent(model), "hi", **_trace())
    assert result.output == "fine"
    assert len(wire.requests) == 4
    retrying = rows.of(TraceEventType.LLM_RETRYING)
    assert [(r["attempt"], r["max_attempts"], r["wait_source"]) for r in retrying] == [
        (1, 3, "retry_after"),
        (2, 3, "fixed"),
        (3, 3, "fixed"),
    ]
    assert [r["wait_ms"] for r in retrying] == [1000, 2000, 2000]
    assert waits == [1.0, 2.0]  # the transport's two; the loop's is an asyncio.sleep
    # llm_step_models counts every attempt at both levels.
    (step,) = rows.of(TraceEventType.LLM_STEP_MODELS)
    assert step["models"][0]["calls"] == 4
    assert step["models"][0]["retries"] == 3


@pytest.mark.asyncio
async def test_the_budget_is_never_exceeded_whichever_level_fails(wire, waits, rows):
    """Everything fails: still exactly ``max_retries + 1`` requests, then
    ``LLMTransientError`` naming every attempt."""
    wire.script(
        (429, ERROR, None),
        (503, ERROR, None),
        (200, IN_BODY_ERROR, None),
        (200, IN_BODY_ERROR, None),
        (503, ERROR, None),
    )
    with pytest.raises(LLMTransientError) as caught:
        await run_agent_with_retry(Agent(_model(max_retries=3)), "hi", **_trace())
    assert len(wire.requests) == 4
    assert caught.value.attempts == 4
    assert caught.value.requested_wait_ms is None
    assert caught.value.reason == "retry_exhausted"
    assert len(rows.of(TraceEventType.LLM_RETRYING)) == 3


@pytest.mark.asyncio
async def test_a_spent_transport_budget_leaves_the_loop_nothing(wire, waits, rows):
    """The transport spends the whole budget on 503s: the 503 it hands back
    is not re-run by the loop."""
    wire.script((503, ERROR, None))
    with pytest.raises(LLMTransientError) as caught:
        await run_agent_with_retry(Agent(_model(max_retries=2)), "hi", **_trace())
    assert len(wire.requests) == 3
    assert caught.value.status_code == 503
    assert [r["attempt"] for r in rows.of(TraceEventType.LLM_RETRYING)] == [1, 2]


@pytest.mark.parametrize("count", [0, 1, 3])
@pytest.mark.asyncio
async def test_count_n_gives_exactly_n_extra_attempts_then_the_backup(count, wire, waits, rows):
    """At the loop level (in-body errors) and at the transport level (503s)
    alike: ``max_retries=n`` is n extra requests, then the backup."""
    for failure in ((200, IN_BODY_ERROR, None), (503, ERROR, None)):
        wire.requests.clear()
        rows.all.clear()
        wire.script(*([failure] * (count + 1)), (200, completion("backup"), None))
        primary = _model(name="primary", max_retries=count)
        backup = _model(name="backup", max_retries=count)
        result = await run_agent_with_retry_fallback(
            Agent(primary), "hi", backups=[Backup.of(backup)], **_trace()
        )
        assert result.output == "backup"
        assert len(wire.requests) == count + 2, failure
        assert len(rows.of(TraceEventType.LLM_RETRYING)) == count
        (hop,) = rows.of(TraceEventType.LLM_FALLBACK)
        assert hop["reason"] == "retry_exhausted"


@pytest.mark.asyncio
async def test_a_backup_hop_starts_a_fresh_budget_with_its_own_settings(wire, waits, rows):
    wire.script(
        (503, ERROR, None),  # primary, max 0: straight on
        (503, ERROR, None),  # backup, max 2: retry 1
        (503, ERROR, None),  # retry 2
        (200, completion("backup"), None),
    )
    result = await run_agent_with_retry_fallback(
        Agent(_model(name="p", max_retries=0)),
        "hi",
        backups=[Backup.of(_model(name="b", max_retries=2))],
        **_trace(),
    )
    assert result.output == "backup"
    assert len(wire.requests) == 4
    assert [(r["attempt"], r["max_attempts"]) for r in rows.of(TraceEventType.LLM_RETRYING)] == [
        (1, 2),
        (2, 2),
    ]


# ---------------------------------------------------------------------------
# Retry-After over the cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retry_after_over_the_cap_goes_to_the_backup(wire, waits, rows):
    wire.script((429, ERROR, {"retry-after": "3600"}), (200, completion("backup"), None))
    result = await run_agent_with_retry_fallback(
        Agent(_model(name="p", max_retries=3, retry_after_max_seconds=120)),
        "hi",
        backups=[Backup.of(_model(name="b"))],
        **_trace(),
    )
    assert result.output == "backup"
    assert len(wire.requests) == 2  # no retry of the primary, at either level
    assert rows.of(TraceEventType.LLM_RETRYING) == []
    (hop,) = rows.of(TraceEventType.LLM_FALLBACK)
    assert hop["reason"] == "retry_after_exceeds_cap"
    assert hop["requested_wait_ms"] == 3_600_000
    assert hop["status_code"] == 429


@pytest.mark.asyncio
async def test_retry_after_over_the_cap_with_no_backup_is_llm_transient(wire, waits, rows):
    wire.script((429, ERROR, {"retry-after-ms": "900000"}))
    with pytest.raises(LLMTransientError) as caught:
        await run_agent_with_retry_fallback(
            Agent(_model(max_retries=3, retry_after_max_seconds=60)), "hi", **_trace()
        )
    assert len(wire.requests) == 1
    assert caught.value.requested_wait_ms == 900_000
    assert caught.value.reason == "retry_after_exceeds_cap"
    assert "15 min" in llm_transient_detail(caught.value.requested_wait_ms)


@pytest.mark.asyncio
async def test_retry_after_ignored_when_off_never_stops_on_the_cap(wire, waits, rows):
    wire.script((429, ERROR, {"retry-after": "3600"}), (200, completion("ok"), None))
    result = await run_agent_with_retry(
        Agent(_model(max_retries=3, honor_retry_after=False, retry_after_max_seconds=60)),
        "hi",
        **_trace(),
    )
    assert result.output == "ok"
    (row,) = rows.of(TraceEventType.LLM_RETRYING)
    assert row["wait_source"] == "exponential_jitter"


def test_the_transient_detail_names_the_requested_wait():
    assert llm_transient_detail(None) == (
        "The AI model is temporarily unavailable. Please try again in a moment."
    )
    assert "1 h 2 min 5 s" in llm_transient_detail(3_725_000)
    assert "asked to wait 1 s" in llm_transient_detail(10)


# ---------------------------------------------------------------------------
# What the transport re-sends never repeats the run
# ---------------------------------------------------------------------------


def _tool_call(name: str) -> dict:
    body = completion()
    body["choices"][0]["message"] = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "call-1", "type": "function", "function": {"name": name, "arguments": "{}"}}
        ],
    }
    body["choices"][0]["finish_reason"] = "tool_calls"
    return body


@pytest.mark.asyncio
async def test_a_429_mid_tool_loop_does_not_rerun_earlier_tool_calls(wire, waits, rows):
    """Step 1 calls a tool; step 2's request gets a 429. The transport
    re-sends ONLY that request: the tool ran once, not twice."""
    ran: list[str] = []
    agent = Agent(_model(max_retries=3))

    @agent.tool_plain
    def lookup() -> str:
        ran.append("lookup")
        return "42"

    wire.script(
        (200, _tool_call("lookup"), None),
        (429, ERROR, {"retry-after": "1"}),
        (200, completion("the answer is 42"), None),
    )
    result = await run_agent_with_retry(agent, "hi", **_trace())
    assert result.output == "the answer is 42"
    assert ran == ["lookup"]
    assert len(wire.requests) == 3
    (row,) = rows.of(TraceEventType.LLM_RETRYING)
    assert row["status_code"] == 429


# ---------------------------------------------------------------------------
# Trace rows and frames
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_llm_retrying_row_carries_the_retry(wire, waits, rows):
    wire.script(
        (429, ERROR, {"retry-after-ms": "1500", "anthropic-ratelimit-requests-remaining": "0"}),
        (200, completion(), None),
    )
    await run_agent_with_retry(Agent(_model(max_retries=4)), "hi", **_trace())
    (row,) = rows.of(TraceEventType.LLM_RETRYING)
    assert row == {
        "model_name": "some-model",
        "model_display_name": "some-model",
        "status_code": 429,
        "error_kind": None,
        "attempt": 1,
        "max_attempts": 4,
        "wait_ms": 1500,
        "retry_after_ms": 1500,
        "wait_source": "retry_after",
        "rate_limit": {
            "retry_after": "1500ms",
            "remaining": {"anthropic-ratelimit-requests-remaining": "0"},
        },
    }


def test_the_recovery_frame_carries_the_numbers_and_gates_the_name():
    payload = {
        "model_name": "some-model",
        "model_display_name": "Some Model",
        "status_code": 429,
        "attempt": 2,
        "max_attempts": 3,
        "wait_ms": 17000,
        "wait_source": "retry_after",
    }
    numbers = {"wait_ms": 17000, "attempt": 2, "max_attempts": 3}
    assert _recovery_frame(TraceEventType.LLM_RETRYING, payload, False) == {
        "type": "recovery",
        "event_type": "llm_retrying",
        **numbers,
    }
    assert _recovery_frame(TraceEventType.LLM_RETRYING, payload, True) == {
        "type": "recovery",
        "event_type": "llm_retrying",
        **numbers,
        "model_name": "Some Model",
    }
    # The frame names its own turn.
    assert _recovery_frame(TraceEventType.LLM_FALLBACK, {}, False, "turn-7") == {
        "type": "recovery",
        "event_type": "llm_fallback",
        "turn_id": "turn-7",
    }


@pytest.mark.unattributed_model_calls("an automation-like call with no trace, on purpose")
@pytest.mark.asyncio
async def test_no_trace_means_a_silent_retry(wire, waits, rows):
    """An automation step with no audit event (or any call with no trace)
    still retries — no row, no error."""
    wire.script((503, ERROR, None), (200, IN_BODY_ERROR, None), (200, completion("ok"), None))
    result = await run_agent_with_retry(Agent(_model(max_retries=3)), "hi")
    assert result.output == "ok"
    assert len(wire.requests) == 3
    assert rows.of(TraceEventType.LLM_RETRYING) == []


# ---------------------------------------------------------------------------
# The loop level alone
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openrouter_in_body_error_retries_in_the_loop(wire, waits, rows):
    """OpenRouter's second path: an error inside a 200 — invisible to the
    transport — is re-run by the loop, by the model's wait rule (never a
    Retry-After)."""
    wire.script((200, IN_BODY_ERROR, {"retry-after": "30"}), (200, completion("ok"), None))
    result = await run_agent_with_retry(
        Agent(_model("openrouter", max_retries=2)), "hi", **_trace()
    )
    assert result.output == "ok"
    assert waits == []  # no transport retry
    (row,) = rows.of(TraceEventType.LLM_RETRYING)
    assert row["wait_source"] == "exponential_jitter"
    # OpenRouterModel raises the 200's error body as a ModelHTTPError with
    # its own code — the transport had passed it as a 200.
    assert row["status_code"] == 502
    assert "rate_limit" not in row


@pytest.mark.asyncio
async def test_a_permanent_error_is_never_retried(wire, waits, rows):
    wire.script((400, ERROR, None), (200, completion(), None))
    with pytest.raises(ModelHTTPError):
        await run_agent_with_retry(Agent(_model(max_retries=3)), "hi", **_trace())
    assert len(wire.requests) == 1
    assert rows.of(TraceEventType.LLM_RETRYING) == []


@pytest.mark.parametrize("kind", sorted(k.value for k in _NO_HTTP_CLIENT_KINDS))
@pytest.mark.asyncio
async def test_xai_and_hugging_face_retry_at_the_loop_level(kind, rows):
    """No HTTP client of ours (xAI's gRPC; Hugging Face's own client): the
    loop retries a temporary failure with the model's own settings."""
    model = _model(kind, max_retries=2)
    agent = MagicMock()
    agent.model = model
    ok = MagicMock(output="ok", usage=None)
    ok.all_messages = MagicMock(return_value=[])
    busy = ModelHTTPError(status_code=503, model_name="m", body="")
    agent.run = AsyncMock(side_effect=[busy, busy, ok])
    result = await run_agent_with_retry(agent, "hi", **_trace())
    assert result is ok
    assert agent.run.await_count == 3
    retrying = rows.of(TraceEventType.LLM_RETRYING)
    assert [(r["attempt"], r["max_attempts"]) for r in retrying] == [(1, 2), (2, 2)]


@pytest.mark.asyncio
async def test_a_test_double_uses_the_column_defaults(rows):
    """An untagged model (a FunctionModel) runs with ``max_retries=3``."""
    calls: list[int] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(1)
        if len(calls) <= 3:
            raise ModelHTTPError(status_code=503, model_name="double", body="")
        return ModelResponse(parts=[TextPart("ok")])

    model = FunctionModel(fn)
    assert retry_policy_of(model).settings == RetrySettings()
    result = await run_agent_with_retry(Agent(model), "hi", **_trace())
    assert result.output == "ok"
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_the_loop_waits_by_the_models_rule(rows):
    """``fixed`` waits exactly its value at the loop level too."""
    calls: list[int] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(1)
        if len(calls) == 1:
            raise ModelHTTPError(status_code=529, model_name="double", body="")
        return ModelResponse(parts=[TextPart("ok")])

    model = FunctionModel(fn)
    tag_retry_policy(
        model,
        RetryPolicy(RetrySettings(wait_strategy=RetryWaitStrategy.FIXED, fixed_wait_seconds=9)),
    )
    with patch("backend.agents.llm.asyncio.sleep", new=AsyncMock()) as slept:
        await run_agent_with_retry(Agent(model), "hi", **_trace())
    slept.assert_awaited_once_with(9.0)
    (row,) = rows.of(TraceEventType.LLM_RETRYING)
    assert (row["status_code"], row["wait_ms"], row["wait_source"]) == (529, 9000, "fixed")


@pytest.mark.asyncio
async def test_no_retry_after_the_final_answer_started_streaming(rows):
    """Once text reached the client the failure propagates unchanged
    — no retry at either level."""
    calls: list[int] = []

    async def stream_fn(messages, info):
        calls.append(1)
        yield "Part of the answer"
        await asyncio.sleep(0.15)  # past stream_text's 0.1 s grouping window
        raise ModelHTTPError(status_code=503, model_name="double", body="")

    chunks: list[str] = []

    async def _chunk(text: str) -> None:
        chunks.append(text)

    token = _text_chunk_cb.set(_chunk)
    try:
        with pytest.raises(ModelHTTPError):
            await run_agent_streaming(
                Agent(FunctionModel(stream_function=stream_fn)), "hi", **_trace()
            )
    finally:
        _text_chunk_cb.reset(token)
    assert len(calls) == 1
    assert chunks
    assert rows.of(TraceEventType.LLM_RETRYING) == []


# ---------------------------------------------------------------------------
# A session whose commit fails never stops the retry
# ---------------------------------------------------------------------------


class _FailingCommitSession:
    """A caller's session whose commit raises — a dropped DB connection."""

    def __init__(self, *, rollback_fails: bool = False) -> None:
        self.commits = 0
        self.rollbacks = 0
        self.rollback_fails = rollback_fails

    def in_transaction(self) -> bool:
        return True

    async def commit(self) -> None:
        from sqlalchemy.exc import OperationalError

        self.commits += 1
        raise OperationalError("COMMIT", {}, Exception("server closed the connection"))

    async def rollback(self) -> None:
        self.rollbacks += 1
        if self.rollback_fails:
            raise RuntimeError("rollback failed too")


@pytest.mark.parametrize("rollback_fails", [False, True])
@pytest.mark.asyncio
async def test_a_failing_commit_before_a_transport_wait_still_retries(
    rollback_fails, wire, waits, rows
):
    from backend.agents.llm import release_session_during_retry_waits

    db = _FailingCommitSession(rollback_fails=rollback_fails)
    wire.script((429, ERROR, {"retry-after": "1"}), (200, completion("after the retry"), None))
    with release_session_during_retry_waits(db):
        result = await run_agent_with_retry(Agent(_model(max_retries=2)), "hi", **_trace())
    assert result.output == "after the retry"
    assert len(wire.requests) == 2  # the retry happened
    assert waits == [1.0]
    # One release before the call (no connection held across a model
    # call) and one before the transport's wait - each failed, neither stopped it.
    assert (db.commits, db.rollbacks) == (2, 2)


@pytest.mark.parametrize("rollback_fails", [False, True])
@pytest.mark.asyncio
async def test_a_failing_commit_before_a_loop_wait_still_retries(rollback_fails, rows):
    from backend.agents.llm import release_session_during_retry_waits

    calls: list[int] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(1)
        if len(calls) == 1:
            raise ModelHTTPError(status_code=503, model_name="double", body="")
        return ModelResponse(parts=[TextPart("after the retry")])

    db = _FailingCommitSession(rollback_fails=rollback_fails)
    with release_session_during_retry_waits(db):
        result = await run_agent_with_retry(Agent(FunctionModel(fn)), "hi", **_trace())
    assert result.output == "after the retry"
    assert len(calls) == 2  # the retry happened
    # A release before each of the two calls and one before the
    # loop's wait - each failed, none stopped the retry.
    assert (db.commits, db.rollbacks) == (3, 3)
