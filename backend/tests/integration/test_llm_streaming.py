"""Tests for run_agent_streaming — chunk delivery, retry invariants, and ContextVar isolation.

Cases covered:
  1. Chunks arrive at the callback in order.
  2. Full accumulated text equals concatenation of all chunks (return value).
  3. No callback set (_text_chunk_cb unset) — still accumulates and returns text, no crash.
  4. Transient error BEFORE first chunk → one retry → success; LLM_RETRYING trace event fired.
  5. Transient error AFTER a chunk was emitted → re-raised immediately, no retry.
  6. Both attempts fail pre-chunk → LLMTransientError raised.
  7. _send_chunk_frame unit: RuntimeError from send_json is re-raised as WebSocketDisconnect.
  8. After a turn (success), _text_chunk_cb is reset (no leakage to the next turn).

Cases NOT duplicated here (already covered elsewhere):
  - run_agent_streaming_fallback: test_llm_fallback.py
  - Failed-turn WebSocket persistence patterns: test_failed_turn_persistence.py

All tests are hermetic: no network calls, no database required.
asyncio.sleep is bypassed by patching random.uniform to near-zero.
"""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import WebSocketDisconnect
from pydantic_ai.exceptions import ModelHTTPError

from backend.agents.llm import (
    LLMTransientError,
    _text_chunk_cb,
    run_agent_streaming,
)
from backend.api.chat import _send_chunk_frame
from backend.db.constants import TraceEventType

# ---------------------------------------------------------------------------
# Fake streaming agent infrastructure
# ---------------------------------------------------------------------------


# These tests script "an attempt, its one retry, then the
# backup" — test doubles run with one retry (`one_retry_test_doubles`).
pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")


class _FakeStreamResult:
    """Fake stream result whose stream_text() is an async generator.

    Args:
        chunks: text deltas to yield in order.
        raise_at: if 0, raise before any chunk; if N (>0), raise after the Nth chunk.
        raise_exc: the exception to raise (default: a transient ModelHTTPError 503).
    """

    def __init__(
        self,
        chunks: list[str],
        raise_at: int | None = None,
        raise_exc: Exception | None = None,
    ) -> None:
        self.chunks = chunks
        self.raise_at = raise_at
        self._exc = raise_exc or ModelHTTPError(status_code=503, model_name="fake-model", body="")

    async def stream_text(self, *, delta: bool = False):
        if self.raise_at == 0:
            raise self._exc
        for i, chunk in enumerate(self.chunks):
            yield chunk
            if self.raise_at is not None and (i + 1) == self.raise_at:
                raise self._exc

    def all_messages(self) -> list:
        return []

    @property
    def usage(self):
        return None


class _FakeStreamingAgent:
    """Fake pydantic-ai Agent that yields pre-scripted FakeStreamResult objects.

    ``results`` is consumed in call order; call_count tracks how many times
    run_stream() was entered.
    """

    def __init__(self, results: list[_FakeStreamResult]) -> None:
        self._results = results
        self.call_count = 0
        self.model = SimpleNamespace(model_name="fake-model")
        self._system_prompts = ()
        self._function_tools = {}

    def run_stream(self, _input, **_kwargs):
        idx = self.call_count
        self.call_count += 1
        result = self._results[idx]

        @asynccontextmanager
        async def _cm():
            yield result

        return _cm()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _transient_exc() -> ModelHTTPError:
    return ModelHTTPError(status_code=503, model_name="fake-model", body="")


# ===========================================================================
# Case 1 — chunks arrive at the callback in order
# ===========================================================================


@pytest.mark.asyncio
async def test_chunks_arrive_at_callback_in_order() -> None:
    """Callback receives all deltas in the order they were yielded."""
    chunks = ["Hello", " ", "world", "!"]
    captured: list[str] = []

    async def _cb(chunk: str) -> None:
        captured.append(chunk)

    token = _text_chunk_cb.set(_cb)
    try:
        agent = _FakeStreamingAgent([_FakeStreamResult(chunks)])
        await run_agent_streaming(agent, "anything")
    finally:
        _text_chunk_cb.reset(token)

    assert captured == chunks


# ===========================================================================
# Case 2 — return value equals full accumulated text
# ===========================================================================


@pytest.mark.asyncio
async def test_returns_full_accumulated_text() -> None:
    """run_agent_streaming returns the exact concatenation of all yielded chunks."""
    chunks = ["Hello", " ", "world"]
    captured: list[str] = []

    async def _cb(chunk: str) -> None:
        captured.append(chunk)

    token = _text_chunk_cb.set(_cb)
    try:
        agent = _FakeStreamingAgent([_FakeStreamResult(chunks)])
        result = await run_agent_streaming(agent, "anything")
    finally:
        _text_chunk_cb.reset(token)

    assert result == "Hello world"
    # Callback must have seen all three chunks too
    assert captured == chunks


# ===========================================================================
# Case 3 — no callback set — still works, no crash
# ===========================================================================


@pytest.mark.asyncio
async def test_no_callback_when_unset() -> None:
    """With _text_chunk_cb unset (default None), streaming still accumulates text."""
    # Ensure we're running with the default (no cb) — reset any lingering value
    # in case a previous test's finally block failed.
    token = _text_chunk_cb.set(None)
    try:
        agent = _FakeStreamingAgent([_FakeStreamResult(["alpha", " ", "beta"])])
        result = await run_agent_streaming(agent, "anything")
    finally:
        _text_chunk_cb.reset(token)

    assert result == "alpha beta"


# ===========================================================================
# Case 4 — transient error BEFORE first chunk → one retry → success
# ===========================================================================


@pytest.mark.asyncio
async def test_retry_when_transient_error_before_first_chunk() -> None:
    """Transient error pre-first-chunk triggers exactly one retry; chunks from the
    retry arrive at the callback and the full text is returned."""
    captured: list[str] = []

    async def _cb(chunk: str) -> None:
        captured.append(chunk)

    token = _text_chunk_cb.set(_cb)
    try:
        agent = _FakeStreamingAgent(
            [
                _FakeStreamResult(chunks=[], raise_at=0),  # attempt 1: fail before any chunk
                _FakeStreamResult(chunks=["retry", " ", "ok"]),  # attempt 2: success
            ]
        )
        audit_id = uuid4()
        seq = [0]

        with (
            patch("backend.agents.llm.random.uniform", return_value=0.001),
            patch("backend.agents.llm.write_trace_event") as mock_write,
        ):
            result = await run_agent_streaming(
                agent,
                "anything",
                audit_event_id=audit_id,
                seq=seq,
            )
    finally:
        _text_chunk_cb.reset(token)

    # Both attempts were made
    assert agent.call_count == 2
    # Chunks from the successful retry arrived in order
    assert captured == ["retry", " ", "ok"]
    # Return value equals the concatenation
    assert result == "retry ok"
    # LLM_RETRYING trace event was emitted exactly once
    assert mock_write.call_count == 1
    call_args = mock_write.call_args.args
    assert call_args[2] == TraceEventType.LLM_RETRYING
    assert call_args[0] == audit_id


# ===========================================================================
# Case 5 — transient error AFTER a chunk was emitted → re-raised immediately
# ===========================================================================


@pytest.mark.asyncio
async def test_no_retry_when_transient_error_after_first_chunk() -> None:
    """Critical invariant: once a chunk has been emitted to the client no retry may
    happen.  A transient error after the first chunk must propagate immediately.
    call_count == 1 is the load-bearing assertion."""
    captured: list[str] = []

    async def _cb(chunk: str) -> None:
        captured.append(chunk)

    token = _text_chunk_cb.set(_cb)
    try:
        agent = _FakeStreamingAgent(
            [
                _FakeStreamResult(chunks=["A"], raise_at=1),  # one chunk emitted, then error
                _FakeStreamResult(chunks=["should not arrive"]),  # never used
            ]
        )

        with (
            patch("backend.agents.llm.random.uniform", return_value=0.001),
            patch("backend.agents.llm.write_trace_event"),
        ):
            with pytest.raises(ModelHTTPError):
                await run_agent_streaming(agent, "anything")
    finally:
        _text_chunk_cb.reset(token)

    # No retry — only one call to run_stream
    assert agent.call_count == 1
    # The one emitted chunk arrived before the error
    assert captured == ["A"]


# ===========================================================================
# Case 6 — both attempts fail pre-chunk → LLMTransientError
# ===========================================================================


@pytest.mark.asyncio
async def test_both_attempts_fail_pre_chunk_raises_llm_transient_error() -> None:
    """If both the initial attempt and the retry fail before any chunk is emitted,
    run_agent_streaming wraps the error in LLMTransientError."""
    token = _text_chunk_cb.set(None)
    try:
        agent = _FakeStreamingAgent(
            [
                _FakeStreamResult(chunks=[], raise_at=0),  # attempt 1: fail
                _FakeStreamResult(chunks=[], raise_at=0),  # attempt 2: fail
            ]
        )

        with (
            patch("backend.agents.llm.random.uniform", return_value=0.001),
            patch("backend.agents.llm.write_trace_event"),
        ):
            with pytest.raises(LLMTransientError) as exc_info:
                await run_agent_streaming(agent, "anything")
    finally:
        _text_chunk_cb.reset(token)

    exc = exc_info.value
    assert exc.attempts == 2
    assert agent.call_count == 2


# ===========================================================================
# Case 7 — _send_chunk_frame: RuntimeError re-raised as WebSocketDisconnect
# ===========================================================================


@pytest.mark.asyncio
async def test_send_chunk_frame_raises_websocket_disconnect_on_closed_socket() -> None:
    """_send_chunk_frame wraps the 'send after close' RuntimeError as WebSocketDisconnect."""
    ws = MagicMock()
    ws.send_json = AsyncMock(
        side_effect=RuntimeError("Cannot call 'send' once a close message has been sent")
    )

    with pytest.raises(WebSocketDisconnect):
        await _send_chunk_frame(ws, "turn-1", "hello")


# ===========================================================================
# Case 8 — _text_chunk_cb is reset after a turn (no leakage)
# ===========================================================================


@pytest.mark.asyncio
async def test_text_chunk_cb_does_not_leak_after_reset() -> None:
    """After resetting the ContextVar token, a subsequent run_agent_streaming call
    with no callback set does NOT invoke the previous callback."""
    leaked: list[str] = []

    async def _leaked_cb(chunk: str) -> None:
        leaked.append(chunk)

    # Turn 1: set the callback, stream, then reset (mirrors chat.py finally block)
    token = _text_chunk_cb.set(_leaked_cb)
    agent1 = _FakeStreamingAgent([_FakeStreamResult(["turn1"])])
    turn1_result = await run_agent_streaming(agent1, "turn 1")
    _text_chunk_cb.reset(token)  # ← explicit reset, as chat.py does in finally

    assert turn1_result == "turn1"
    assert leaked == ["turn1"]  # callback was active during turn 1

    # Turn 2: no callback set — start fresh (default=None after reset above)
    agent2 = _FakeStreamingAgent([_FakeStreamResult(["turn2"])])
    turn2_result = await run_agent_streaming(agent2, "turn 2")

    assert turn2_result == "turn2"
    # The leaked_cb must NOT have been called during turn 2
    assert leaked == ["turn1"], "Leaked callback was invoked during turn 2 — ContextVar leaked!"
