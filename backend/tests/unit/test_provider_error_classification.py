"""The classification of a provider error reported inside the stream
 — ``backend.agents.llm.classify_provider_error`` and
``normalise_provider_error``. Pure: no network, no database."""

from __future__ import annotations

import httpx2
import openai
import pytest
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError

from backend.agents.llm import (
    LLMTransientError,
    ProviderStreamError,
    _failure_name,
    _is_transient,
    classify_provider_error,
    normalise_provider_error,
    stream_failure_regenerable,
)
from backend.agents.llm import _stream_reset_reason as stream_reset_reason

OVERLOADED = "Upstream error from Nvidia: Service temporarily overloaded"


@pytest.mark.parametrize(
    ("body", "message", "expected"),
    [
        # OpenRouter: a numeric code — 429 / 5xx temporary.
        ({"code": 502, "message": OVERLOADED}, OVERLOADED, (502, "overloaded", True)),
        ({"code": 503, "message": "x"}, "x", (503, "unavailable", True)),
        ({"code": "500", "message": "x"}, "x", (500, "server_error", True)),
        ({"code": 429, "message": "x"}, "x", (429, "rate_limited", True)),
        ({"code": 504, "message": "x"}, "x", (504, "timeout", True)),
        # Any other 4xx is permanent — even if the message sounds temporary.
        ({"code": 400, "message": "x"}, "x", (400, "invalid_request", False)),
        ({"code": 401, "message": "x"}, "x", (401, "auth", False)),
        ({"code": 403, "message": "x"}, "x", (403, "permission", False)),
        ({"code": 404, "message": "x"}, "x", (404, "not_found", False)),
        ({"code": 402, "message": "overloaded"}, "overloaded", (402, "billing", False)),
        # A kind with no numeric code.
        (
            {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
            "Overloaded",
            (None, "overloaded", True),
        ),
        ({"error": {"type": "rate_limit_error"}}, "", (None, "rate_limited", True)),
        ({"error": {"type": "api_error"}}, "", (None, "server_error", True)),
        ({"error": {"type": "invalid_request_error"}}, "", (None, "invalid_request", False)),
        ({"error": {"type": "authentication_error"}}, "", (None, "auth", False)),
        ({"error": {"type": "permission_error"}}, "", (None, "permission", False)),
        ({"code": "invalid_api_key", "type": "invalid_request_error"}, "", (None, "auth", False)),
        ({"code": "rate_limit_exceeded"}, "", (None, "rate_limited", True)),
        ({"code": None, "type": "server_error"}, "", (None, "server_error", True)),
        ({"status": "UNAVAILABLE"}, "", (None, "unavailable", True)),
        # No code at all: temporary.
        (
            {"message": "Something went wrong"},
            "Something went wrong",
            (None, "provider_error", True),
        ),
        (None, "", (None, "provider_error", True)),
        ({"message": "timed out upstream"}, "timed out upstream", (None, "timeout", True)),
        # A code below 400 says nothing.
        ({"code": 200, "message": "x"}, "x", (None, "provider_error", True)),
    ],
)
def test_classification(body, message, expected):
    assert classify_provider_error(body, message) == expected


def _bare_api_error(body: object, message: str = OVERLOADED) -> openai.APIError:
    return openai.APIError(
        message, httpx2.Request("POST", "https://gateway.test/v1/chat/completions"), body=body
    )


def test_a_bare_openai_api_error_is_normalised_with_its_cause_kept():
    original = _bare_api_error({"code": 502, "message": OVERLOADED})
    exc = normalise_provider_error(original, "nvidia/nemotron")
    assert isinstance(exc, ProviderStreamError)
    assert isinstance(exc, ModelHTTPError)
    assert (exc.status_code, exc.error_kind, exc.transient) == (502, "overloaded", True)
    assert exc.model_name == "nvidia/nemotron"
    assert exc.provider_message == OVERLOADED
    assert _is_transient(exc)
    # The path accepts it, as the provider's error.
    assert stream_failure_regenerable(exc)
    assert stream_reset_reason(exc) == "model_error"


def test_a_permanent_error_is_not_transient():
    exc = normalise_provider_error(_bare_api_error({"code": 400, "message": "bad"}), "m")
    assert isinstance(exc, ProviderStreamError)
    assert not _is_transient(exc)


def test_the_message_is_bounded():
    exc = normalise_provider_error(_bare_api_error({"code": 502, "message": "x" * 10_000}), "m")
    assert isinstance(exc, ProviderStreamError)
    assert len(exc.provider_message) == 300
    assert len(str(exc)) < 400


@pytest.mark.parametrize(
    "exc",
    [
        openai.APIConnectionError(request=httpx2.Request("POST", "https://gateway.test")),
        openai.APIStatusError(
            "bad",
            response=httpx2.Response(500, request=httpx2.Request("POST", "https://gateway.test")),
            body=None,
        ),
        ModelAPIError(model_name="m", message="Connection error."),
        ModelHTTPError(status_code=503, model_name="m", body="busy"),
        ValueError("not a provider error"),
    ],
)
def test_anything_else_is_left_unchanged(exc):
    assert normalise_provider_error(exc, "m") is exc


def test_an_anthropic_style_status_error_under_a_200_is_normalised():
    """pydantic-ai before 2.52 wrapped the Anthropic SDK's in-stream error (a
    status error carrying the stream's 200) as a plain ``ModelAPIError``."""

    class _Status200(Exception):
        status_code = 200
        body = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}

    wrapped = ModelAPIError(model_name="claude-opus-4-7", message=str(_Status200.body))
    wrapped.__cause__ = _Status200()
    exc = normalise_provider_error(wrapped, "fallback-name")
    assert isinstance(exc, ProviderStreamError)
    assert (exc.status_code, exc.error_kind, exc.transient) == (None, "overloaded", True)
    assert exc.model_name == "claude-opus-4-7"
    assert exc.provider_message == "Overloaded"


class _AnthropicStatus(Exception):
    """An Anthropic SDK status error: its own ``status_code`` and ``body``."""

    def __init__(self, status_code: int, body: object) -> None:
        super().__init__("status error")
        self.status_code = status_code
        self.body = body


_OVERLOADED_BODY = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}


def test_an_anthropic_in_stream_error_raised_as_model_http_error_is_normalised():
    """pydantic-ai 2.52+ raises the Anthropic SDK's in-stream error (a status
    error carrying the stream's 200) as a ``ModelHTTPError`` with the status
    its type names — 529 for ``overloaded_error``. It is
    normalised as before: temporary, kind ``overloaded``, no code."""
    wrapped = ModelHTTPError(status_code=529, model_name="claude-opus-4-7", body=_OVERLOADED_BODY)
    wrapped.__cause__ = _AnthropicStatus(200, _OVERLOADED_BODY)
    exc = normalise_provider_error(wrapped, "fallback-name")
    assert isinstance(exc, ProviderStreamError)
    assert (exc.status_code, exc.error_kind, exc.transient) == (None, "overloaded", True)
    assert exc.model_name == "claude-opus-4-7"
    assert exc.provider_message == "Overloaded"


@pytest.mark.parametrize(
    "cause",
    [
        # A real HTTP error reply: the SDK error carries its >= 400 status.
        _AnthropicStatus(529, _OVERLOADED_BODY),
        # No integer status on the cause (Gemini's errors): left as it is.
        type("_GeminiLike", (Exception,), {"details": _OVERLOADED_BODY})(),
        None,
    ],
)
def test_a_model_http_error_from_a_real_http_reply_is_left_unchanged(cause):
    exc = ModelHTTPError(status_code=529, model_name="m", body=_OVERLOADED_BODY)
    exc.__cause__ = cause
    assert normalise_provider_error(exc, "m") is exc


def test_the_transient_error_carries_the_kind():
    exc = LLMTransientError("m", 502, 2, error_kind="overloaded")
    assert exc.error_kind == "overloaded"
    assert "overloaded" in str(exc)
    assert LLMTransientError("m", 503, 2).error_kind is None


# --- Connection failures and httpx2 transport errors ------------


def _connection_model_api_error() -> ModelAPIError:
    wrapped = ModelAPIError(model_name="m", message="Connection error.")
    wrapped.__cause__ = openai.APIConnectionError(
        request=httpx2.Request("POST", "https://gateway.test")
    )
    return wrapped


@pytest.mark.parametrize(
    "exc",
    [
        httpx2.ReadError("reset"),
        httpx2.ReadTimeout("slow"),
        httpx2.RemoteProtocolError("peer closed"),
        httpx2.ConnectError("refused"),
    ],
)
def test_httpx2_transport_errors_are_transient_and_a_dropped_connection(exc):
    assert _is_transient(exc)
    assert stream_failure_regenerable(exc)
    assert stream_reset_reason(exc) == "connection_dropped"


def test_a_connection_failure_model_api_error_is_transient_and_not_normalised():
    exc = _connection_model_api_error()
    assert _is_transient(exc)
    assert normalise_provider_error(exc, "m") is exc
    assert stream_reset_reason(exc) == "connection_dropped"


def test_a_model_api_error_with_no_connection_cause_is_not_transient():
    assert not _is_transient(ModelAPIError(model_name="m", message="something else"))


def test_a_wrapped_connection_failure_is_named_by_its_innermost_error():
    """pydantic-ai 2.55 wraps a stream that breaks mid-read as ``ModelAPIError``
    from ``APIConnectionError`` from ``httpx2.ReadError``; the
    ``llm_stream_regenerated`` row still names ``ReadError``."""
    connection = openai.APIConnectionError(request=httpx2.Request("POST", "https://gateway.test"))
    connection.__cause__ = httpx2.ReadError("reset")
    wrapped = ModelAPIError(model_name="m", message="Connection error.")
    wrapped.__cause__ = connection
    assert _failure_name(wrapped) == "ReadError"
    assert _failure_name(httpx2.ReadError("reset")) == "ReadError"
    # Anything the provider reported keeps its own name.
    assert _failure_name(ModelHTTPError(status_code=503, model_name="m", body="busy")) == (
        "ModelHTTPError"
    )
    assert _failure_name(ModelAPIError(model_name="m", message="other")) == "ModelAPIError"


def _wrapped_bare_api_error(body: object, message: str) -> ModelAPIError:
    """What pydantic-ai 2.52+ raises for the OpenAI SDK's bare in-stream
    ``APIError``: a plain ``ModelAPIError`` caused by it."""
    bare = openai.APIError(message, httpx2.Request("POST", "https://gateway.test"), body=body)
    wrapped = ModelAPIError(model_name="nvidia/nemotron-ultra", message=message)
    wrapped.__cause__ = bare
    return wrapped


def test_a_wrapped_bare_api_error_with_a_string_body_is_normalised():
    """``data: {"error": "Upstream overloaded"}`` — the SDK's body is the
    string, its message a generic one; the string names the kind."""
    exc = normalise_provider_error(
        _wrapped_bare_api_error("Upstream overloaded", "An error occurred during streaming"), "m"
    )
    assert isinstance(exc, ProviderStreamError)
    assert (exc.status_code, exc.error_kind, exc.transient) == (None, "overloaded", True)
    assert exc.provider_message == "Upstream overloaded"
    assert stream_reset_reason(exc) == "model_error"


def test_a_wrapped_bare_api_error_with_a_dict_body_is_normalised():
    exc = normalise_provider_error(
        _wrapped_bare_api_error({"code": 502, "message": OVERLOADED}, OVERLOADED), "m"
    )
    assert isinstance(exc, ProviderStreamError)
    assert (exc.status_code, exc.error_kind, exc.transient) == (502, "overloaded", True)


@pytest.mark.parametrize(
    "cause",
    [
        httpx2.ReadError("reset"),
        openai.APIConnectionError(request=httpx2.Request("POST", "https://gateway.test")),
    ],
)
def test_a_model_api_error_wrapping_a_connection_failure_is_a_dropped_connection(cause):
    exc = ModelAPIError(model_name="m", message="Connection error.")
    exc.__cause__ = cause
    assert stream_reset_reason(exc) == "connection_dropped"


@pytest.mark.parametrize(
    "cause",
    [
        # An undecodable 200 body (pydantic-ai 2.54).
        ValueError("Expecting value: line 1 column 1 (char 0)"),
        # Hugging Face's in-stream TextGenerationError / a sub-400
        # MistralError (2.52) — anything that is not a connection failure.
        RuntimeError("Input validation error"),
        None,
    ],
)
def test_any_other_plain_model_api_error_is_a_model_error(cause):
    """Only a wrapped connection failure is ``connection_dropped``."""
    exc = ModelAPIError(model_name="m", message="the provider failed")
    exc.__cause__ = cause
    assert stream_reset_reason(exc) == "model_error"


def test_a_real_anthropic_in_stream_error_through_the_adapter_is_normalised():
    """The same as above through pydantic-ai's own Anthropic error
    mapping rather than a hand-built ``ModelHTTPError`` (2.63 sets
    ``in_stream`` and the status its type names; the SDK error keeps the 200)."""
    import anthropic
    from pydantic_ai.models.anthropic._errors import map_api_errors

    response = httpx2.Response(
        200, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    )
    sdk_error = anthropic.APIStatusError("Overloaded", response=response, body=_OVERLOADED_BODY)
    with pytest.raises(ModelHTTPError) as raised, map_api_errors("claude-opus-4-7"):
        raise sdk_error
    assert raised.value.status_code == 529
    assert raised.value.in_stream is True
    exc = normalise_provider_error(raised.value, "fallback-name")
    assert isinstance(exc, ProviderStreamError)
    assert (exc.status_code, exc.error_kind, exc.transient) == (None, "overloaded", True)
    assert exc.provider_message == "Overloaded"


def test_a_bare_sdk_cause_in_stream_error_from_openrouter_is_normalised():
    """OpenRouter after the first chunk. pydantic-ai raises
    ``_map_openrouter_error`` (``in_stream=True``, body the message string) from
    the SDK's bare ``openai.APIError``; the in-stream rule reads the bare cause."""
    import httpx
    from pydantic_ai.models.openrouter import _map_openrouter_error, _OpenRouterError

    mapped = _map_openrouter_error(
        _OpenRouterError(code=502, message="Upstream overloaded"), "or-model", in_stream=True
    )
    assert mapped.in_stream is True and isinstance(mapped.body, str)
    mapped.__cause__ = openai.APIError(
        "An error occurred during streaming",
        request=httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions"),
        body="Upstream overloaded",
    )
    exc = normalise_provider_error(mapped, "fallback-name")
    assert isinstance(exc, ProviderStreamError)
    assert (exc.status_code, exc.error_kind, exc.transient) == (None, "overloaded", True)
    assert exc.provider_message == "Upstream overloaded"


def _gemini_in_stream(code: int, status: str, message: str) -> ModelHTTPError:
    from google.genai import errors
    from pydantic_ai.models.google import _map_api_error

    response = httpx2.Response(
        200, request=httpx2.Request("POST", "https://generativelanguage.googleapis.com")
    )
    sdk_error = errors.APIError(
        code, {"error": {"code": code, "message": message, "status": status}}, response
    )
    mapped = _map_api_error(sdk_error, "gemini-x")
    mapped.__cause__ = sdk_error
    assert mapped.in_stream is True and isinstance(mapped.body, dict)
    return mapped


def test_a_gemini_in_stream_error_with_a_dict_body_is_normalised():
    """Gemini's error chunk inside a 200 stream is a ``ModelHTTPError``
    with ``in_stream=True`` and the ``details`` dict as body (no cause status)."""
    mapped = _gemini_in_stream(503, "UNAVAILABLE", "The model is overloaded.")
    exc = normalise_provider_error(mapped, "fallback-name")
    assert isinstance(exc, ProviderStreamError)
    assert (exc.status_code, exc.error_kind, exc.transient) == (503, "unavailable", True)
    assert exc.provider_message == "The model is overloaded."


def test_a_gemini_in_stream_refusal_keeps_the_providers_code():
    """The refusal row/admin socket carry ``provider_code``; normalising must not drop it."""
    from backend.providers.refusal import classify_model_refusal

    mapped = _gemini_in_stream(400, "INVALID_ARGUMENT", "API key not valid")
    exc = normalise_provider_error(mapped, "fallback-name")
    assert isinstance(exc, ProviderStreamError)
    refusal = classify_model_refusal(exc)
    assert refusal is not None
    assert refusal.provider_code == "INVALID_ARGUMENT"
    # Same as the unnormalised error reports.
    assert refusal.provider_code == classify_model_refusal(mapped).provider_code
