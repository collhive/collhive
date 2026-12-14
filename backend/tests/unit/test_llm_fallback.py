"""Unit tests for run_agent_with_retry_fallback and run_agent_streaming_fallback.

All tests are hermetic: no network calls, no database required.
The fake agent drives behaviour by inspecting whether a ``model=`` override was
passed via kwargs, simulating primary failure and backup success.
"""

from contextlib import asynccontextmanager
from unittest.mock import MagicMock, patch

import pytest
from pydantic_ai.exceptions import ModelHTTPError

from backend.agents.llm import (
    Backup,
    LLMTransientError,
    run_agent_streaming_fallback,
    run_agent_with_retry_fallback,
)

# ---------------------------------------------------------------------------
# Fake agent helpers
# ---------------------------------------------------------------------------


class _FakeResult:
    """Minimal stand-in for a pydantic-ai run result."""

    def __init__(self, output: str) -> None:
        self.output = output


class _FakeAgent:
    """Controllable fake agent.

    Primary .run() raises *primary_exc* (if set) unless a ``model=`` override
    is present in kwargs, in which case it returns *backup_result*.
    """

    def __init__(
        self,
        *,
        primary_exc: Exception | None = None,
        backup_result: str = "backup-answer",
        primary_result: str = "primary-answer",
    ) -> None:
        self.primary_exc = primary_exc
        self.backup_result = backup_result
        self.primary_result = primary_result
        # Record every call so tests can introspect them.
        self.run_calls: list[dict] = []
        self.stream_calls: list[dict] = []
        # Minimal model attribute so _model_name_of() doesn't crash.
        self.model = MagicMock()
        self.model.model_name = "primary-model"

    async def run(self, input: object, **kwargs: object) -> _FakeResult:  # noqa: A002
        self.run_calls.append({"input": input, "kwargs": kwargs})
        if "model" in kwargs:
            # Backup path — always succeeds.
            return _FakeResult(self.backup_result)
        if self.primary_exc is not None:
            raise self.primary_exc
        return _FakeResult(self.primary_result)

    @asynccontextmanager
    async def run_stream(self, input: object, **kwargs: object):  # noqa: A002
        self.stream_calls.append({"input": input, "kwargs": kwargs})
        if "model" in kwargs:
            # Backup streaming path — always succeeds via a trivial stream.
            yield _FakeStreamResult(self.backup_result)
            return
        if self.primary_exc is not None:
            raise self.primary_exc
        yield _FakeStreamResult(self.primary_result)


class _FakeStreamResult:
    """Minimal stand-in for the pydantic-ai streaming result context."""

    def __init__(self, text: str) -> None:
        self._text = text

    async def stream_text(self, delta: bool = False):  # noqa: FBT001, FBT002
        yield self._text


# ---------------------------------------------------------------------------
# Shared kwargs used by all tests — no audit side-effects needed.
# ---------------------------------------------------------------------------

_COMMON = {
    "backups": [],
    "audit_event_id": None,
    "seq": None,
}


# ---------------------------------------------------------------------------
# Test 1: no fallback model — LLMTransientError propagates unchanged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_fallback_raises_llm_transient_error(monkeypatch):
    """With no backups, LLMTransientError from the primary is re-raised."""
    # Patch asyncio.sleep so tests don't actually wait.
    monkeypatch.setattr("asyncio.sleep", lambda _: _noop())

    transient = LLMTransientError(model_name="primary-model", status_code=429, attempts=2)
    agent = _FakeAgent(primary_exc=transient)

    # run_agent_with_retry calls agent.run twice; wrap at the retry level by having
    # the underlying wrapper itself raise LLMTransientError.
    with patch(
        "backend.agents.llm.run_agent_with_retry",
        side_effect=LLMTransientError(model_name="primary-model", status_code=429, attempts=2),
    ):
        with pytest.raises(LLMTransientError):
            await run_agent_with_retry_fallback(
                agent,
                "hello",
                backups=[],
                audit_event_id=None,
                seq=None,
            )


# ---------------------------------------------------------------------------
# Test 2: fallback is used when primary raises LLMTransientError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fallback_used_when_primary_exhausted(monkeypatch):
    """When primary exhausts retries (LLMTransientError), fallback model is called."""
    monkeypatch.setattr("asyncio.sleep", lambda _: _noop())

    fake_fallback_model = MagicMock(name="backup-model")
    calls: list[dict] = []

    async def _fake_run_agent_with_retry(agent, input, **kwargs):  # noqa: A002
        calls.append(kwargs)
        if "model" not in kwargs:
            raise LLMTransientError(model_name="primary-model", status_code=503, attempts=2)
        # Backup call — succeed.
        return _FakeResult("backup-answer")

    with patch("backend.agents.llm.run_agent_with_retry", side_effect=_fake_run_agent_with_retry):
        result = await run_agent_with_retry_fallback(
            _FakeAgent(),
            "hello",
            backups=[Backup(name="backup-model", model=fake_fallback_model)],
            audit_event_id=None,
            seq=None,
        )

    assert result.output == "backup-answer"
    # Two calls: first without model= (primary), second with model= (backup).
    assert len(calls) == 2
    assert "model" not in calls[0]
    assert calls[1]["model"] is fake_fallback_model


# ---------------------------------------------------------------------------
# Test 3: fallback also fires on a hard (non-transient) ModelHTTPError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fallback_used_on_model_http_error(monkeypatch):
    """Non-transient ModelHTTPError from the primary also triggers fallback."""
    monkeypatch.setattr("asyncio.sleep", lambda _: _noop())

    fake_fallback_model = MagicMock(name="backup-model")
    calls: list[dict] = []

    # ModelHTTPError with a 400 (non-transient) — run_agent_with_retry would re-raise it
    # without wrapping in LLMTransientError.
    hard_error = ModelHTTPError(status_code=400, model_name="primary-model")

    async def _fake_run_agent_with_retry(agent, input, **kwargs):  # noqa: A002
        calls.append(kwargs)
        if "model" not in kwargs:
            raise hard_error
        return _FakeResult("backup-answer")

    with patch("backend.agents.llm.run_agent_with_retry", side_effect=_fake_run_agent_with_retry):
        result = await run_agent_with_retry_fallback(
            _FakeAgent(),
            "hello",
            backups=[Backup(name="backup-model", model=fake_fallback_model)],
            audit_event_id=None,
            seq=None,
        )

    assert result.output == "backup-answer"
    assert len(calls) == 2
    assert "model" not in calls[0]
    assert calls[1]["model"] is fake_fallback_model


# ---------------------------------------------------------------------------
# Test 4a: streaming fallback fires on LLMTransientError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streaming_fallback_used_on_transient_error(monkeypatch):
    """Streaming wrapper falls back to backup model on LLMTransientError."""
    monkeypatch.setattr("asyncio.sleep", lambda _: _noop())

    fake_fallback_model = MagicMock(name="backup-model")
    calls: list[dict] = []

    async def _fake_run_agent_streaming(agent, input, **kwargs):  # noqa: A002
        calls.append(kwargs)
        if "model" not in kwargs:
            raise LLMTransientError(model_name="primary-model", status_code=503, attempts=2)
        return "backup-streamed-answer"

    with patch("backend.agents.llm.run_agent_streaming", side_effect=_fake_run_agent_streaming):
        result = await run_agent_streaming_fallback(
            _FakeAgent(),
            "hello",
            backups=[Backup(name="backup-model", model=fake_fallback_model)],
            audit_event_id=None,
            seq=None,
        )

    assert result == "backup-streamed-answer"
    assert len(calls) == 2
    assert "model" not in calls[0]
    assert calls[1]["model"] is fake_fallback_model


# ---------------------------------------------------------------------------
# Test 4b: streaming does NOT fall back on a raw (non-LLMTransientError) exception
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streaming_does_not_fallback_on_raw_error(monkeypatch):
    """A raw error that is not LLMTransientError propagates without triggering fallback."""
    monkeypatch.setattr("asyncio.sleep", lambda _: _noop())

    fake_fallback_model = MagicMock(name="backup-model")
    calls: list[dict] = []

    raw_error = RuntimeError("post-first-chunk failure")

    async def _fake_run_agent_streaming(agent, input, **kwargs):  # noqa: A002
        calls.append(kwargs)
        raise raw_error

    with patch("backend.agents.llm.run_agent_streaming", side_effect=_fake_run_agent_streaming):
        with pytest.raises(RuntimeError, match="post-first-chunk failure"):
            await run_agent_streaming_fallback(
                _FakeAgent(),
                "hello",
                backups=[Backup(name="backup-model", model=fake_fallback_model)],
                audit_event_id=None,
                seq=None,
            )

    # Only one call — fallback was never attempted.
    assert len(calls) == 1
    assert "model" not in calls[0]


# ---------------------------------------------------------------------------
# Async no-op helper
# ---------------------------------------------------------------------------


async def _noop():
    pass
