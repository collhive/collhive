"""Tests for run_agent_with_retry, _is_transient, _status_of, and LLMTransientError.

All tests are hermetic: no network calls, no database required.
asyncio.sleep is effectively bypassed by mocking random.uniform to return ~1ms,
keeping test execution fast without patching asyncio internals.
"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from pydantic_ai.exceptions import ModelHTTPError

from backend.agents.llm import (
    LLMTransientError,
    _is_transient,
    _status_of,
    run_agent_with_retry,
)

# ---------------------------------------------------------------------------
# Agent stub helpers
# ---------------------------------------------------------------------------


# These tests script "an attempt, its one retry, then the
# backup" — test doubles run with one retry (`one_retry_test_doubles`).
pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")


def _make_agent(model_name: str = "test-model") -> MagicMock:
    """Return a stub agent whose .model.model_name is set."""
    agent = MagicMock()
    agent.run = AsyncMock()
    agent.model = MagicMock()
    agent.model.model_name = model_name
    return agent


def _make_http_error(status: int) -> ModelHTTPError:
    return ModelHTTPError(status_code=status, model_name="test-model", body="")


def _make_run_result(output: object = "ok") -> MagicMock:
    """Return a minimal run-result mock compatible with pydantic-ai's RunResult interface.

    _emit_output_validation_retries calls result.all_messages() synchronously, so
    we must pin it to a plain (sync) MagicMock returning an empty list.  A bare
    AsyncMock would make every attribute an AsyncMock too, which would cause
    _emit_output_validation_retries to receive a coroutine instead of a list.
    """
    result = MagicMock()
    result.output = output
    result.all_messages = MagicMock(return_value=[])
    return result


# ---------------------------------------------------------------------------
# Case 1: _is_transient — HTTP status codes
# 429/502/503/504/529 are transient; 400/401/403/404/422/500/501 are NOT.
# 500 is deliberately excluded: it usually means a real model-side bug,
# not overload.  Retrying spams the provider; fast-fail is safer.
# If 500 is later added to _TRANSIENT_STATUS_CODES this test fails, which
# is the right outcome — forces an explicit decision.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status,expected",
    [
        (429, True),
        (502, True),
        (503, True),
        (504, True),
        (529, True),  # Anthropic's overloaded_error as an HTTP reply
        (400, False),
        (401, False),
        (403, False),
        (404, False),
        (422, False),
        (500, False),
        (501, False),
    ],
)
def test_is_transient_recognises_5xx_and_429(status: int, expected: bool) -> None:
    """_is_transient returns True only for the configured transient status codes."""
    assert _is_transient(_make_http_error(status)) is expected


# ---------------------------------------------------------------------------
# Case 2: _is_transient — network errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc_cls",
    [
        httpx.ConnectError,
        httpx.ReadTimeout,
        httpx.RemoteProtocolError,
    ],
)
def test_is_transient_recognises_network_errors(exc_cls) -> None:
    """_is_transient returns True for all configured httpx network error types."""
    assert _is_transient(exc_cls("network down")) is True


# ---------------------------------------------------------------------------
# Case 3: _is_transient — unrelated exceptions must NOT be classified transient
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("nope"),
        TypeError("nope"),
        RuntimeError("nope"),
    ],
)
def test_is_transient_rejects_unrelated_exceptions(exc: Exception) -> None:
    """_is_transient returns False for arbitrary non-HTTP, non-network exceptions."""
    assert _is_transient(exc) is False


# ---------------------------------------------------------------------------
# Case 4: _status_of
# ---------------------------------------------------------------------------


def test_status_of_returns_status_for_modelhttperror_or_none() -> None:
    """_status_of extracts status_code from ModelHTTPError; returns None otherwise."""
    assert _status_of(_make_http_error(503)) == 503
    assert _status_of(httpx.ConnectError("x")) is None
    assert _status_of(ValueError("x")) is None


# ---------------------------------------------------------------------------
# Case 5: first attempt succeeds — no retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_agent_with_retry_returns_result_on_first_success() -> None:
    """run_agent_with_retry returns the result immediately; agent.run called once."""
    agent = _make_agent()
    ok_result = _make_run_result("ok")
    agent.run.side_effect = [ok_result]

    result = await run_agent_with_retry(agent, "hi")

    assert result is ok_result
    assert agent.run.call_count == 1


# ---------------------------------------------------------------------------
# Case 6: transient error on first attempt — succeeds on retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_agent_with_retry_retries_on_transient_then_succeeds() -> None:
    """A transient 503 on the first call triggers one retry; second call succeeds."""
    agent = _make_agent()
    ok_result = _make_run_result("ok")
    agent.run.side_effect = [_make_http_error(503), ok_result]

    with patch("backend.agents.llm.random.uniform", return_value=0.001):
        result = await run_agent_with_retry(agent, "hi")

    assert result is ok_result
    assert agent.run.call_count == 2


# ---------------------------------------------------------------------------
# Case 7: both attempts fail — LLMTransientError raised with correct attributes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_agent_with_retry_raises_llm_transient_error_after_two_failures() -> None:
    """Two consecutive 503 errors exhaust the retry budget; LLMTransientError raised."""
    agent = _make_agent()
    err1 = _make_http_error(503)
    err2 = _make_http_error(503)
    agent.run.side_effect = [err1, err2]

    with patch("backend.agents.llm.random.uniform", return_value=0.001):
        with pytest.raises(LLMTransientError) as exc_info:
            await run_agent_with_retry(agent, "hi")

    exc = exc_info.value
    assert exc.attempts == 2
    assert exc.status_code == 503
    assert exc.model_name == "test-model"
    # The second exception is the direct cause
    assert exc.__cause__ is err2


# ---------------------------------------------------------------------------
# Case 8: non-transient error — re-raised immediately, not wrapped
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_agent_with_retry_does_not_retry_on_non_transient() -> None:
    """A non-transient 401 is re-raised as the original ModelHTTPError immediately."""
    agent = _make_agent()
    err = _make_http_error(401)
    agent.run.side_effect = [err]

    with pytest.raises(ModelHTTPError) as exc_info:
        await run_agent_with_retry(agent, "hi")

    # Identity check: must be the *same object*, not a wrapped copy.
    assert exc_info.value is err
    assert agent.run.call_count == 1


# ---------------------------------------------------------------------------
# Case 9: trace event emitted when audit_event_id + seq are provided
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_agent_with_retry_emits_trace_event_when_audit_id_and_seq_provided() -> None:
    """A retried 503 emits a write_trace_event call with the correct payload."""
    agent = _make_agent()
    ok_result = _make_run_result("ok")
    agent.run.side_effect = [_make_http_error(503), ok_result]

    audit_id = uuid4()
    seq = [5]

    with (
        patch("backend.agents.llm.random.uniform", return_value=0.001),
        patch("backend.agents.llm.write_trace_event") as mock_write,
    ):
        result = await run_agent_with_retry(
            agent,
            "hi",
            audit_event_id=audit_id,
            seq=seq,
            actor="subagent",
        )

    assert result is ok_result
    mock_write.assert_called_once()

    call = mock_write.call_args
    # Positional signature: (audit_event_id, sequence, event_type, actor, payload)
    args = call.args
    assert args[0] == audit_id
    assert args[1] == 5  # sequence before increment

    # event_type should be the LLM_RETRYING enum member
    from backend.db.constants import TraceEventType

    assert args[2] == TraceEventType.LLM_RETRYING

    assert args[3] == "subagent"

    payload = args[4]
    assert payload["model_name"] == "test-model"
    assert payload["status_code"] == 503
    assert payload["attempt"] == 1
    assert "retry_after_ms" in payload

    # seq must have been incremented: the retry row, then the call's own
    # `llm_step_models` row, written through its own writer.
    assert seq[0] == 7


# ---------------------------------------------------------------------------
# Case 10: no trace event when audit args are omitted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_agent_with_retry_skips_trace_event_when_audit_args_omitted() -> None:
    """Without audit_event_id / seq, write_trace_event is never called."""
    agent = _make_agent()
    ok_result = _make_run_result("ok")
    agent.run.side_effect = [_make_http_error(503), ok_result]

    with (
        patch("backend.agents.llm.random.uniform", return_value=0.001),
        patch("backend.agents.llm.write_trace_event") as mock_write,
    ):
        # No audit_event_id, no seq — optional-args path used by admin / wrappers.
        await run_agent_with_retry(agent, "hi")

    mock_write.assert_not_called()
