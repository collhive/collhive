"""Provider errors delivered inside the stream retry and reach the backup
list.

An OpenRouter model answered with an HTTP 200 SSE
stream whose first event was ``{"error": {"code": 502, "message":
"Upstream error from Nvidia: Service temporarily overloaded"}}``. The OpenAI
SDK raised it as a bare ``openai.APIError`` (no HTTP status) while
pydantic-ai peeked at the first chunk; CollHive recognised only
``ModelHTTPError`` / network errors, so the turn made no retry, never reached
the persona's backup and ended ``internal_error``. The Anthropic SDK's
in-stream ``overloaded_error`` had the same gap (a plain ``ModelAPIError``).

Since pydantic-ai 2.52 the shapes differ: the bare
``openai.APIError`` arrives wrapped in a plain ``ModelAPIError`` (its body the
event's ``error`` field, a dict or a bare string), and Anthropic's event as a
``ModelHTTPError`` with the status its error type names (529 for
``overloaded_error``). Both shapes are normalised, as is the 2.40 one.

``backend.agents.llm.normalise_provider_error`` now maps both onto a
``ProviderStreamError`` (a ``ModelHTTPError``) where every model call is
made: a temporary error gets one retry then the backup list, a permanent one
goes straight to the backups, and one after text reached the client takes
#the reset + regeneration.

Driven through a REAL pydantic-ai ``OpenRouterModel`` / ``OpenAIChatModel``
/ ``AnthropicModel`` over ``httpx2.MockTransport``
(``backend/tests/fixtures/fake_llm_gateway.py``) — the engine directly, then
a persona turn end to end through ``_process_turn``.
"""

from __future__ import annotations

import os
import uuid
from typing import Any
from unittest.mock import patch

import openai
import pytest
import pytest_asyncio
from pydantic_ai import Agent
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelHTTPError,
    UnexpectedModelBehavior,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.llm import (
    Backup,
    FinalTextStreamer,
    LLMTransientError,
    ProviderStreamError,
    run_agent_streaming_fallback,
    run_agent_with_retry_fallback,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.tests.fixtures.fake_llm_gateway import (
    FakeAnthropicAPI,
    FakeOpenAIGateway,
    connect_failure,
    drop,
    error,
    malformed,
    no_code_error,
    string_error,
    text_then_error,
)
from backend.tests.integration.test_stream_reset import (
    BACKUP_ANSWER,
    LONG_PARTIAL,
    SAME_ANSWER,
    _Client,
)

# These tests script "an attempt, its one retry, then the
# backup" — test doubles run with one retry (`one_retry_test_doubles`).
pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")


ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

PRIMARY = "nvidia/nemotron-ultra"
PRIMARY_DISPLAY = "Nemotron Ultra"
BACKUP = "mistralai/mistral-large"
BACKUP_DISPLAY = "Mistral Large"
ANSWER = "Your items: Alpha, Beta, Gamma, Delta and Others."


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------


class _Rows:
    """Every trace row the engine writes, in order."""

    def __init__(self) -> None:
        self.all: list[tuple[TraceEventType, dict | None]] = []
        self.steps: list[dict] = []

    def write(self, audit_event_id, sequence, event_type, actor, payload=None):
        self.all.append((event_type, payload))

    def write_step(self, audit_event_id, sequence, event_type, actor, payload, stream_payload):
        self.all.append((event_type, payload))
        self.steps.append(payload)

    def types(self) -> list[TraceEventType]:
        return [t for t, _ in self.all if t != TraceEventType.LLM_STEP_MODELS]

    def of(self, event_type: TraceEventType) -> list[dict]:
        return [p for t, p in self.all if t == event_type]

    def __enter__(self) -> _Rows:
        self._patches = [
            patch("backend.agents.llm.write_trace_event", side_effect=self.write),
            patch("backend.agents.llm.write_trace_event_streamed_as", side_effect=self.write_step),
            patch("backend.agents.llm.random.uniform", return_value=0.001),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for p in reversed(self._patches):
            p.stop()


def _backup(gateway: Any) -> Backup:
    return Backup(name=gateway.name, model=gateway.model(), display_name=gateway.display_name)


async def _persona_run(primary: Any, backups: list[Any]) -> tuple[Any, _Rows, _Client]:
    """A chat turn's persona run: ``run_agent_with_retry_fallback`` with the
    final-answer streamer (so the request streams, as in production)."""
    client = _Client()
    with client, _Rows() as rows:
        streamer = FinalTextStreamer.for_turn()
        assert streamer is not None
        result = await run_agent_with_retry_fallback(
            Agent(primary.model(), output_type=str),
            "what items do I have?",
            backups=[_backup(b) for b in backups],
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
            agent_purpose="tool_loop",
            text_streamer=streamer,
        )
    return result, rows, client


def _models(step: dict) -> list[tuple]:
    return [(m["display_name"], m["role"], m["calls"], m["failed"]) for m in step["models"]]


@pytest.mark.asyncio
async def test_a_temporary_in_stream_error_is_retried_and_the_retry_answers():
    primary = FakeOpenAIGateway(PRIMARY, [error(502), ANSWER], display_name=PRIMARY_DISPLAY)

    result, rows, client = await _persona_run(primary, [])

    assert result.output == ANSWER
    assert client.text == ANSWER
    assert primary.requests == 2
    assert rows.types() == [TraceEventType.LLM_RETRYING]
    (retry,) = rows.of(TraceEventType.LLM_RETRYING)
    # The failure row names the model and says what went wrong —
    # never "None".
    assert retry["model_display_name"] == PRIMARY_DISPLAY
    assert retry["status_code"] == 502
    assert retry["error_kind"] == "overloaded"
    (step,) = rows.steps
    assert step["models"][0]["retries"] == 1
    assert _models(step) == [(PRIMARY_DISPLAY, "primary", 2, False)]


@pytest.mark.asyncio
async def test_a_temporary_error_twice_moves_to_the_backup_and_the_step_names_both():
    primary = FakeOpenAIGateway(
        PRIMARY, [error(502), error(503, "Provider returned error")], display_name=PRIMARY_DISPLAY
    )
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER], display_name=BACKUP_DISPLAY)

    result, rows, client = await _persona_run(primary, [backup])

    assert result.output == BACKUP_ANSWER
    assert client.text == BACKUP_ANSWER
    assert (primary.requests, backup.requests) == (2, 1)
    assert rows.types() == [TraceEventType.LLM_RETRYING, TraceEventType.LLM_FALLBACK]
    (switch,) = rows.of(TraceEventType.LLM_FALLBACK)
    assert switch["reason"] == "retry_exhausted"
    assert switch["status_code"] == 503
    assert switch["error_kind"] == "unavailable"
    assert (switch["from_model_display_name"], switch["to_model_display_name"]) == (
        PRIMARY_DISPLAY,
        BACKUP_DISPLAY,
    )
    (step,) = rows.steps
    assert _models(step) == [
        (PRIMARY_DISPLAY, "primary", 2, True),
        (BACKUP_DISPLAY, "backup", 1, False),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "kind"),
    [(400, "invalid_request"), (401, "auth"), ("403", "permission")],
)
async def test_a_permanent_in_stream_error_goes_straight_to_the_backup(code, kind):
    primary = FakeOpenAIGateway(
        PRIMARY, [error(code, "Provider rejected the request")], display_name=PRIMARY_DISPLAY
    )
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER], display_name=BACKUP_DISPLAY)

    result, rows, _client = await _persona_run(primary, [backup])

    assert result.output == BACKUP_ANSWER
    # No retry of a permanent error.
    assert (primary.requests, backup.requests) == (1, 1)
    assert rows.types() == [TraceEventType.LLM_FALLBACK]
    (switch,) = rows.of(TraceEventType.LLM_FALLBACK)
    assert switch["reason"] == "model_error"
    assert switch["status_code"] == int(code)
    assert switch["error_kind"] == kind


@pytest.mark.asyncio
async def test_a_permanent_kind_with_no_code_goes_straight_to_the_backup():
    primary = FakeOpenAIGateway(
        PRIMARY, [error(code="invalid_api_key", message="Incorrect API key provided")]
    )
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER])

    result, rows, _client = await _persona_run(primary, [backup])

    assert result.output == BACKUP_ANSWER
    assert (primary.requests, backup.requests) == (1, 1)
    (switch,) = rows.of(TraceEventType.LLM_FALLBACK)
    assert (switch["status_code"], switch["error_kind"]) == (None, "auth")


@pytest.mark.asyncio
async def test_an_error_with_no_code_at_all_is_temporary():
    primary = FakeOpenAIGateway(PRIMARY, [no_code_error(), ANSWER])

    result, rows, _client = await _persona_run(primary, [])

    assert result.output == ANSWER
    assert primary.requests == 2
    (retry,) = rows.of(TraceEventType.LLM_RETRYING)
    assert retry["status_code"] is None
    assert retry["error_kind"] == "provider_error"


@pytest.mark.asyncio
async def test_without_backups_a_temporary_error_ends_as_the_transient_error():
    primary = FakeOpenAIGateway(PRIMARY, [error(502), error(502)])

    with pytest.raises(LLMTransientError) as exc_info:
        await _persona_run(primary, [])

    exc = exc_info.value
    assert (exc.status_code, exc.error_kind, exc.attempts) == (502, "overloaded", 2)
    # The provider's own error stays reachable for the logs.
    normalised = exc.__cause__
    assert isinstance(normalised, ProviderStreamError)
    # pydantic-ai 2.55 wraps the SDK's bare APIError in a ModelAPIError
    # so it is found down the cause chain, not at its head.
    chain, cause = [], normalised.__cause__
    while cause is not None:
        chain.append(cause)
        cause = cause.__cause__
    assert any(isinstance(c, openai.APIError) for c in chain)
    assert "Service temporarily overloaded" in str(normalised)
    assert primary.requests == 2


@pytest.mark.asyncio
async def test_without_backups_a_permanent_error_propagates_as_a_hard_http_error():
    primary = FakeOpenAIGateway(PRIMARY, [error(400, "x" * 5000)])

    with pytest.raises(ModelHTTPError) as exc_info:
        await _persona_run(primary, [])

    exc = exc_info.value
    assert isinstance(exc, ProviderStreamError)
    assert (exc.status_code, exc.transient) == (400, False)
    # The provider message is kept, bounded.
    assert len(exc.provider_message) <= 300
    assert len(str(exc)) < 500
    assert primary.requests == 1


@pytest.mark.asyncio
async def test_a_plain_openai_compatible_model_is_normalised_too():
    primary = FakeOpenAIGateway(PRIMARY, [error(502), error(502)], openrouter=False)
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER], openrouter=False)

    result, rows, _client = await _persona_run(primary, [backup])

    assert result.output == BACKUP_ANSWER
    assert rows.types() == [TraceEventType.LLM_RETRYING, TraceEventType.LLM_FALLBACK]


# --- An in-stream error whose `error` is a bare string --------
# `data: {"error": "Upstream overloaded"}`: the OpenAI SDK keeps the string as
# its bare APIError's body, which pydantic-ai 2.52+ wraps in a plain
# ModelAPIError — on 2.55 it was neither retried nor moved to the backup until
# the wrapped bare APIError was recognised whatever its body.


@pytest.mark.asyncio
@pytest.mark.parametrize("openrouter", [True, False], ids=["openrouter", "openai_chat"])
async def test_a_string_in_stream_error_is_retried_then_moves_to_the_backup(openrouter):
    primary = FakeOpenAIGateway(PRIMARY, [string_error(), string_error()], openrouter=openrouter)
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER])

    result, rows, client = await _persona_run(primary, [backup])

    assert result.output == client.text == BACKUP_ANSWER
    assert (primary.requests, backup.requests) == (2, 1)
    assert rows.types() == [TraceEventType.LLM_RETRYING, TraceEventType.LLM_FALLBACK]
    (switch,) = rows.of(TraceEventType.LLM_FALLBACK)
    assert (switch["reason"], switch["status_code"], switch["error_kind"]) == (
        "retry_exhausted",
        None,
        "overloaded",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("openrouter", [True, False], ids=["openrouter", "openai_chat"])
async def test_a_string_in_stream_error_after_text_is_a_model_error_reset(openrouter):
    primary = FakeOpenAIGateway(
        PRIMARY, [text_then_error(LONG_PARTIAL, string_error())], openrouter=openrouter
    )
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER])
    client = _Client()

    with client, _Rows() as rows:
        text = await run_agent_streaming_fallback(
            Agent(primary.model(), output_type=str),
            "what items do I have?",
            backups=[_backup(backup)],
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
            agent_purpose="synthesise",
        )

    assert text == client.text == BACKUP_ANSWER
    assert client.resets == [("model_error", "backup")]
    assert (primary.requests, backup.requests) == (1, 1)
    (regen,) = rows.of(TraceEventType.LLM_STREAM_REGENERATED)
    assert regen["reason"] == "model_error"


@pytest.mark.asyncio
async def test_an_error_after_text_is_reset_and_regenerated_on_the_backup():
    """The reset applies: the synthesis stream showed text, then the provider
    reported an error in the stream — one ``stream_reset`` (``model_error``),
    then the backup writes the answer again; never appended.

    A plain OpenAI-compatible model: ``OpenRouterModel`` maps an error event
    AFTER the first chunk to a ``ModelHTTPError`` itself (only the first
    chunk, which pydantic-ai peeks at, escaped as a bare ``APIError``)."""
    primary = FakeOpenAIGateway(PRIMARY, [text_then_error(LONG_PARTIAL)], openrouter=False)
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER])
    client = _Client()

    with client, _Rows() as rows:
        text = await run_agent_streaming_fallback(
            Agent(primary.model(), output_type=str),
            "what items do I have?",
            backups=[_backup(backup)],
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
            agent_purpose="synthesise",
        )

    assert text == client.text == BACKUP_ANSWER
    assert client.resets == [("model_error", "backup")]
    reset_at = client.log.index(("reset", "model_error", "backup"))
    assert "".join(e[1] for e in client.log[:reset_at] if e[0] == "chunk") == LONG_PARTIAL
    assert (primary.requests, backup.requests) == (1, 1)
    assert rows.types() == [TraceEventType.LLM_STREAM_REGENERATED]
    (regen,) = rows.of(TraceEventType.LLM_STREAM_REGENERATED)
    assert (regen["reason"], regen["status_code"], regen["error_kind"]) == (
        "model_error",
        502,
        "overloaded",
    )
    assert regen["error"] == "ProviderStreamError"


@pytest.mark.asyncio
async def test_a_temporary_error_before_text_on_the_synthesis_stream_retries_then_backs_up():
    primary = FakeOpenAIGateway(PRIMARY, [error(502), error(502)])
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER])
    client = _Client()

    with client, _Rows() as rows:
        text = await run_agent_streaming_fallback(
            Agent(primary.model(), output_type=str),
            "q",
            backups=[_backup(backup)],
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
            agent_purpose="synthesise",
        )

    assert text == client.text == BACKUP_ANSWER
    assert client.resets == []
    assert rows.types() == [TraceEventType.LLM_RETRYING, TraceEventType.LLM_FALLBACK]


# --- Anthropic ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_anthropic_in_stream_overload_is_retried_then_backs_up():
    """The Anthropic SDK raises its in-stream ``overloaded_error`` as a
    status error carrying the stream's 200, which pydantic-ai 2.52+ raises
    as a ``ModelHTTPError`` with status 529 (2.40: a plain ``ModelAPIError``)
    — normalised from its ``error.type`` either way."""
    primary = FakeAnthropicAPI(
        "claude-opus-4-7",
        [error(kind="overloaded_error", message="Overloaded")] * 2,
        display_name="Claude Opus 4.7",
    )
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER], display_name=BACKUP_DISPLAY)

    result, rows, _client = await _persona_run(primary, [backup])

    assert result.output == BACKUP_ANSWER
    assert (primary.requests, backup.requests) == (2, 1)
    (retry,) = rows.of(TraceEventType.LLM_RETRYING)
    assert (retry["status_code"], retry["error_kind"]) == (None, "overloaded")
    (switch,) = rows.of(TraceEventType.LLM_FALLBACK)
    assert switch["reason"] == "retry_exhausted"
    assert switch["from_model_display_name"] == "Claude Opus 4.7"


@pytest.mark.asyncio
async def test_anthropic_in_stream_invalid_request_goes_straight_to_the_backup():
    primary = FakeAnthropicAPI(
        "claude-opus-4-7", [error(kind="invalid_request_error", message="prompt is too long")]
    )
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER])

    result, rows, _client = await _persona_run(primary, [backup])

    assert result.output == BACKUP_ANSWER
    assert (primary.requests, backup.requests) == (1, 1)
    (switch,) = rows.of(TraceEventType.LLM_FALLBACK)
    assert (switch["reason"], switch["error_kind"]) == ("model_error", "invalid_request")


@pytest.mark.asyncio
async def test_anthropic_overload_after_text_is_a_model_error_reset():
    """Before the fix a plain ``ModelAPIError`` after text was reported as a
    dropped connection; it is the provider's error."""
    primary = FakeAnthropicAPI(
        "claude-opus-4-7",
        [text_then_error(LONG_PARTIAL, error(kind="overloaded_error", message="Overloaded"))],
    )
    client = _Client()
    anthropic_backup = FakeAnthropicAPI("claude-opus-4-7", [SAME_ANSWER])

    with client, _Rows() as rows:
        text = await run_agent_streaming_fallback(
            Agent(primary.model(), output_type=str),
            "q",
            backups=[_backup(anthropic_backup)],
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
            agent_purpose="synthesise",
        )

    assert text == client.text == SAME_ANSWER
    assert client.resets == [("model_error", "backup")]
    (regen,) = rows.of(TraceEventType.LLM_STREAM_REGENERATED)
    assert regen["error_kind"] == "overloaded"


# --- Connection failures (pydantic-ai's plain ModelAPIError) -----------------


@pytest.mark.asyncio
async def test_a_connection_failure_is_retried_then_moves_to_the_backup():
    """The connection cannot be made: the OpenAI SDK raises
    ``APIConnectionError``, pydantic-ai wraps it as a plain ``ModelAPIError``
    (no provider body). A transient transport failure: one retry, then the
    backup — never normalised as a provider error."""
    primary = FakeOpenAIGateway(PRIMARY, [connect_failure(), connect_failure()], openrouter=False)
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER], display_name=BACKUP_DISPLAY)

    result, rows, _client = await _persona_run(primary, [backup])

    assert result.output == BACKUP_ANSWER
    assert (primary.requests, backup.requests) == (2, 1)
    assert rows.types() == [TraceEventType.LLM_RETRYING, TraceEventType.LLM_FALLBACK]
    (retry,) = rows.of(TraceEventType.LLM_RETRYING)
    # A network failure: no code, no provider kind ("network error").
    assert (retry["status_code"], retry["error_kind"]) == (None, None)
    (switch,) = rows.of(TraceEventType.LLM_FALLBACK)
    assert switch["reason"] == "retry_exhausted"


@pytest.mark.asyncio
async def test_a_connection_failure_without_backups_ends_as_the_transient_error():
    primary = FakeOpenAIGateway(PRIMARY, [connect_failure(), connect_failure()], openrouter=False)

    with pytest.raises(LLMTransientError) as exc_info:
        await _persona_run(primary, [])

    cause = exc_info.value.__cause__
    # pydantic-ai 2.59+ raises the connection category; still not normalised
    # as a provider error.
    assert isinstance(cause, ModelConnectionError)
    assert not isinstance(cause, ProviderStreamError)
    assert isinstance(cause.__cause__, openai.APIConnectionError)
    assert primary.requests == 2


# --- httpx2 transport errors mid-stream ------------------------------------


@pytest.mark.asyncio
async def test_an_httpx2_read_error_before_text_is_retried_then_moves_to_the_backup():
    """openai 3.x streams over ``httpx2``: a connection reset before any
    text raises a raw ``httpx2.ReadError`` — transient, like ``httpx``'s."""
    primary = FakeOpenAIGateway(PRIMARY, [drop(), drop()], openrouter=False)
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER])

    result, rows, client = await _persona_run(primary, [backup])

    assert result.output == client.text == BACKUP_ANSWER
    assert (primary.requests, backup.requests) == (2, 1)
    assert rows.types() == [TraceEventType.LLM_RETRYING, TraceEventType.LLM_FALLBACK]


@pytest.mark.asyncio
async def test_an_httpx2_read_error_before_text_on_the_synthesis_stream_retries_then_backs_up():
    primary = FakeOpenAIGateway(PRIMARY, [drop(), drop()])
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER])
    client = _Client()

    with client, _Rows() as rows:
        text = await run_agent_streaming_fallback(
            Agent(primary.model(), output_type=str),
            "q",
            backups=[_backup(backup)],
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
            agent_purpose="synthesise",
        )

    assert text == client.text == BACKUP_ANSWER
    assert client.resets == []
    assert rows.types() == [TraceEventType.LLM_RETRYING, TraceEventType.LLM_FALLBACK]


@pytest.mark.asyncio
async def test_an_httpx2_read_error_after_text_is_a_connection_dropped_reset():
    primary = FakeOpenAIGateway(PRIMARY, [drop(LONG_PARTIAL)])
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER])
    client = _Client()

    with client, _Rows() as rows:
        text = await run_agent_streaming_fallback(
            Agent(primary.model(), output_type=str),
            "q",
            backups=[_backup(backup)],
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
            agent_purpose="synthesise",
        )

    assert text == client.text == BACKUP_ANSWER
    assert client.resets == [("connection_dropped", "backup")]
    assert (primary.requests, backup.requests) == (1, 1)
    (regen,) = rows.of(TraceEventType.LLM_STREAM_REGENERATED)
    assert (regen["reason"], regen["error"]) == ("connection_dropped", "ReadError")


# --- A non-streamed 200 whose body is {"error": …} -------------------------


async def _unstreamed(primary: Any, backups: list[Any]) -> tuple[Any, _Rows]:
    """A run with no chunk callback — an automation, a consult — so the
    request is not streamed and the reply is one JSON body."""
    with _Rows() as rows:
        result = await run_agent_with_retry_fallback(
            Agent(primary.model(), output_type=str),
            "q",
            backups=[_backup(b) for b in backups],
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
            agent_purpose="tool_loop",
        )
    return result, rows


@pytest.mark.asyncio
async def test_a_non_streamed_200_error_body_is_retried_then_moves_to_the_backup():
    """A generic OpenAI-compatible model rejects ``{"error": {…}}`` as an
    invalid completion (``UnexpectedModelBehavior``); that body is a
    provider error object, so it is classified like the streamed one."""
    primary = FakeOpenAIGateway(PRIMARY, [error(502), error(502)], openrouter=False)
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER], openrouter=False)

    result, rows = await _unstreamed(primary, [backup])

    assert result.output == BACKUP_ANSWER
    assert (primary.streamed_requests, primary.requests, backup.requests) == (0, 2, 1)
    (retry,) = rows.of(TraceEventType.LLM_RETRYING)
    assert (retry["status_code"], retry["error_kind"]) == (502, "overloaded")
    assert rows.types() == [TraceEventType.LLM_RETRYING, TraceEventType.LLM_FALLBACK]


@pytest.mark.asyncio
async def test_a_non_streamed_200_permanent_error_body_goes_straight_to_the_backup():
    primary = FakeOpenAIGateway(
        PRIMARY, [error(401, "No auth credentials found")], openrouter=False
    )
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER], openrouter=False)

    result, rows = await _unstreamed(primary, [backup])

    assert result.output == BACKUP_ANSWER
    assert (primary.requests, backup.requests) == (1, 1)
    (switch,) = rows.of(TraceEventType.LLM_FALLBACK)
    assert (switch["reason"], switch["status_code"], switch["error_kind"]) == (
        "model_error",
        401,
        "auth",
    )


@pytest.mark.asyncio
async def test_a_genuinely_malformed_reply_keeps_todays_handling():
    """A 200 body that is neither a completion nor an error object stays an
    ``UnexpectedModelBehavior``: no retry, no backup."""
    primary = FakeOpenAIGateway(PRIMARY, [malformed()], openrouter=False)
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER], openrouter=False)

    with pytest.raises(UnexpectedModelBehavior) as exc_info:
        await _unstreamed(primary, [backup])

    assert not isinstance(exc_info.value, ModelAPIError)
    assert (primary.requests, backup.requests) == (1, 0)


# ---------------------------------------------------------------------------
# End to end — a persona turn through `_process_turn`
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _turn(session_factory, primary: Any, backup: Any | None):
    from backend.api import chat as chat_module
    from backend.tests.fixtures.persona_access import (
        connect,
        conversation_selecting,
        make_persona,
    )
    from backend.tests.integration.test_chat_streaming import (
        FakeWebSocket,
        _drain_background_tasks,
    )
    from backend.tests.integration.test_chat_streaming import _make_user as _committed_user
    from backend.tests.integration.test_persona_routing import _make_model, _make_provider

    user = await _committed_user(session_factory)
    async with session_factory() as s:
        provider = await _make_provider(s)
        primary_row = await _make_model(s, provider.id)
        primary_row.display_name = primary.display_name
        backup_row = None
        if backup is not None:
            backup_row = await _make_model(s, provider.id)
            backup_row.display_name = backup.display_name
        persona = await make_persona(
            s,
            model_id=primary_row.id,
            backup_model_id=backup_row.id if backup_row is not None else None,
        )
        await connect(s, user.id, persona.id)
        conv = await conversation_selecting(s, user.id, persona.id)
        await s.commit()
    by_id = {primary_row.id: primary}
    if backup_row is not None:
        by_id[backup_row.id] = backup

    async def _resolve(model_id, _db):
        return by_id[model_id].model()

    ws = FakeWebSocket()
    async with session_factory() as db:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.llm.random.uniform", return_value=0.001),
        ):
            await chat_module._process_turn(
                ws,
                user,
                db,
                {
                    "message": "what items do I have?",
                    "conversation_id": str(conv.id),
                    "client_turn_id": "turn-42",
                },
            )
    await _drain_background_tasks()
    return ws, user


async def _rows_of(session_factory, user_id: uuid.UUID) -> list[Any]:
    from backend.db.models.governance import AgentTraceEvent, AuditEvent

    async with session_factory() as s:
        return list(
            (
                await s.execute(
                    select(AgentTraceEvent)
                    .join(AuditEvent, AuditEvent.id == AgentTraceEvent.audit_event_id)
                    .where(AuditEvent.user_id == user_id)
                    .order_by(AgentTraceEvent.sequence)
                )
            )
            .scalars()
            .all()
        )


def _rendered(frames: list[dict]) -> str:
    text = ""
    for f in frames:
        if f.get("type") == "text_chunk":
            text += f["content"]
        elif f.get("type") == "stream_reset":
            text = ""
    return text


@pytest.mark.asyncio
async def test_turn_a_temporary_error_twice_is_answered_by_the_personas_backup(session_factory):
    """End to end: the persona's OpenRouter model is
    overloaded twice; its backup answers and the turn succeeds."""
    primary = FakeOpenAIGateway(PRIMARY, [error(502), error(502)], display_name=PRIMARY_DISPLAY)
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER], display_name=BACKUP_DISPLAY)

    ws, user = await _turn(session_factory, primary, backup)

    assert ws.frames_of_type("error") == []
    assert ws.frames_of_type("response")[0]["content"] == BACKUP_ANSWER
    assert [f["event_type"] for f in ws.frames_of_type("recovery")] == [
        "llm_retrying",
        "llm_fallback",
    ]
    assert (primary.requests, backup.requests) == (2, 1)
    rows = await _rows_of(session_factory, user.id)
    (retry,) = [r.payload for r in rows if r.event_type == TraceEventType.LLM_RETRYING.value]
    assert (retry["model_display_name"], retry["status_code"], retry["error_kind"]) == (
        PRIMARY_DISPLAY,
        502,
        "overloaded",
    )
    (switch,) = [r.payload for r in rows if r.event_type == TraceEventType.LLM_FALLBACK.value]
    assert (switch["from_model_display_name"], switch["to_model_display_name"]) == (
        PRIMARY_DISPLAY,
        BACKUP_DISPLAY,
    )
    steps = [r.payload for r in rows if r.event_type == TraceEventType.LLM_STEP_MODELS.value]
    answered = [s for s in steps if any(m["display_name"] == BACKUP_DISPLAY for m in s["models"])]
    assert len(answered) == 1
    assert [(m["display_name"], m["role"], m["failed"]) for m in answered[0]["models"]] == [
        (PRIMARY_DISPLAY, "primary", True),
        (BACKUP_DISPLAY, "backup", False),
    ]


@pytest.mark.asyncio
async def test_turn_without_a_backup_ends_with_the_transient_turn_error(session_factory):
    """No backup: the retry is spent and the turn ends with the error a
    model that stays unavailable gives — ``llm_transient``, retryable —
    instead of the ``internal_error`` the raw SDK error used to give."""
    primary = FakeOpenAIGateway(PRIMARY, [error(502), error(502)], display_name=PRIMARY_DISPLAY)

    ws, _user = await _turn(session_factory, primary, None)

    errors = ws.frames_of_type("error")
    assert len(errors) == 1
    assert errors[0]["code"] == "llm_transient"
    assert ws.frames_of_type("response") == []
    assert primary.requests == 2


@pytest.mark.asyncio
async def test_turn_an_error_after_text_is_reset_and_the_backup_writes_the_answer(
    session_factory,
):
    # A plain OpenAI-compatible model (see the engine test above).
    primary = FakeOpenAIGateway(
        PRIMARY, [text_then_error(LONG_PARTIAL)], display_name=PRIMARY_DISPLAY, openrouter=False
    )
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER], display_name=BACKUP_DISPLAY)

    ws, _user = await _turn(session_factory, primary, backup)

    resets = ws.frames_of_type("stream_reset")
    assert [(f["reason"], f["model"]) for f in resets] == [("model_error", "backup")]
    assert ws.frames_of_type("error") == []
    assert ws.frames_of_type("response")[0]["content"] == BACKUP_ANSWER
    assert _rendered(ws.sent) == BACKUP_ANSWER
    reset_at = ws.sent.index(resets[0])
    assert "".join(
        f["content"] for f in ws.sent[:reset_at] if f.get("type") == "text_chunk"
    ).startswith(LONG_PARTIAL[:40])
    # No retry of an answer already shown.
    assert (primary.requests, backup.requests) == (1, 1)


@pytest.mark.asyncio
async def test_turn_an_httpx2_reset_after_text_is_a_connection_dropped_reset(session_factory):
    primary = FakeOpenAIGateway(PRIMARY, [drop(LONG_PARTIAL)], display_name=PRIMARY_DISPLAY)
    backup = FakeOpenAIGateway(BACKUP, [BACKUP_ANSWER], display_name=BACKUP_DISPLAY)

    ws, _user = await _turn(session_factory, primary, backup)

    resets = ws.frames_of_type("stream_reset")
    assert [(f["reason"], f["model"]) for f in resets] == [("connection_dropped", "backup")]
    assert ws.frames_of_type("error") == []
    assert _rendered(ws.sent) == BACKUP_ANSWER
    assert (primary.requests, backup.requests) == (1, 1)
