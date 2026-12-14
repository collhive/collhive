"""A fake OpenAI-compatible gateway (OpenRouter-style) and a fake Anthropic
API, each behind an ``httpx2.MockTransport`` driving a REAL pydantic-ai model
and provider — no network.

Each request plays the gateway's next scripted step:

- ``error(code, message)`` — an HTTP 200 SSE stream whose first event is the
  provider's ``error`` (OpenRouter: ``data: {"error": {"code": 502, …}}``;
  Anthropic: ``event: error`` with ``{"type": "error", "error": {"type": …}}``);
- ``string_error(message)`` (OpenAI-compatible only) — the same, but the
  event's ``error`` is a bare string: ``data: {"error": "Upstream overloaded"}``;
- ``text_then_error(text, …)`` — the answer's first text, a pause past
  ``stream_text``'s 0.1 s debounce, then the same ``error`` event (either
  shape);
- a plain string — the answer, streamed in pieces, then a normal finish;
- ``drop(text)`` — the stream breaks with a raw ``httpx2.ReadError`` (the
  connection reset mid-read), after *text* (past the debounce) or before
  anything (``text=None``);
- ``connect_failure()`` — the connection cannot be made (``httpx2.ConnectError``
  from the transport; the SDK wraps it as ``APIConnectionError`` and
  pydantic-ai as a plain ``ModelAPIError``).

A NON-streamed request (OpenAI-compatible only) gets the step as one JSON
reply: an ``Error`` as a 200 ``{"error": {…}}`` body, ``malformed()`` as a 200
body that is no completion and no error, a string as a normal completion.
The OpenAI client is built with ``max_retries=0`` so the SDK's own retries
never hide what CollHive does.

The OpenAI SDK raises the OpenRouter ``error`` event as a bare
``openai.APIError`` (no HTTP status; ``body`` is the event's ``error``
field, a dict or a string), which pydantic-ai 2.52+ wraps in a plain
``ModelAPIError``; the Anthropic SDK raises its event as an
``APIStatusError`` carrying the stream's 200, which pydantic-ai 2.52+ raises
as a ``ModelHTTPError`` with the status the error type names (529 for
``overloaded_error``) — exactly what a production install sees.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx2
from openai import AsyncOpenAI
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.providers.openrouter import OpenRouterProvider

from backend.providers.labels import ModelLabel, tag_model

# A typical upstream overload message.
OVERLOADED = "Upstream error from Nvidia: Service temporarily overloaded"

# Past `stream_text(delta=True)`'s 0.1 s grouping window, so text sent
# before an error reaches the client before the error does.
_PAST_DEBOUNCE_S = 0.15

_NO_CODE = object()


@dataclass(frozen=True)
class Error:
    """The provider's in-stream ``error`` event. ``code`` — OpenRouter's
    ``error.code`` (omitted with ``_NO_CODE``); ``kind`` — Anthropic's
    ``error.type`` / an OpenAI-style ``type``."""

    code: Any = 502
    message: str = OVERLOADED
    kind: str | None = None


@dataclass(frozen=True)
class StringError:
    """An OpenAI-compatible in-stream error whose ``error`` field is a bare
    string (``data: {"error": "Upstream overloaded"}``) — the SDK keeps it as
    the ``APIError``'s ``body`` (OpenAI-compatible gateways only)."""

    message: str = "Upstream overloaded"


@dataclass(frozen=True)
class TextThenError:
    text: str
    error: Error | StringError


def error(code: Any = 502, message: str = OVERLOADED, *, kind: str | None = None) -> Error:
    return Error(code=code, message=message, kind=kind)


def no_code_error(message: str = "Something went wrong upstream") -> Error:
    return Error(code=_NO_CODE, message=message)


def string_error(message: str = "Upstream overloaded") -> StringError:
    return StringError(message=message)


def text_then_error(text: str, err: Error | StringError | None = None) -> TextThenError:
    return TextThenError(text=text, error=err or error())


@dataclass(frozen=True)
class Drop:
    text: str | None


@dataclass(frozen=True)
class ConnectFailure:
    pass


@dataclass(frozen=True)
class Malformed:
    pass


def drop(text: str | None = None) -> Drop:
    return Drop(text=text)


def connect_failure() -> ConnectFailure:
    return ConnectFailure()


def malformed() -> Malformed:
    return Malformed()


def _reset() -> httpx2.ReadError:
    return httpx2.ReadError("Connection reset by peer")


def _pieces(text: str, size: int = 15) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]


class _Gateway:
    """The shared script and request count of one fake provider."""

    def __init__(self, name: str, steps: list[Any], display_name: str | None = None) -> None:
        self.name = name
        self.display_name = display_name or name
        self.steps = list(steps)
        self.requests = 0
        self.streamed_requests = 0

    def _next(self, request: httpx2.Request) -> tuple[Any, bool]:
        body = json.loads(request.content or b"{}")
        step = self.steps[self.requests]
        self.requests += 1
        stream = bool(body.get("stream"))
        if stream:
            self.streamed_requests += 1
        return step, stream

    def _client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle))

    async def _handle(self, request: httpx2.Request) -> httpx2.Response:
        step, stream = self._next(request)
        if isinstance(step, ConnectFailure):
            raise httpx2.ConnectError("All connection attempts failed", request=request)
        if not stream:
            return self._reply(step)
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=self._events(step)
        )

    def _tag(self, model: Any) -> Any:
        tag_model(
            model,
            ModelLabel(display_name=self.display_name, identifier=self.name, provider="Gateway"),
        )
        return model

    async def _events(self, step: Any) -> AsyncIterator[bytes]:  # pragma: no cover — abstract
        raise NotImplementedError
        yield b""

    def _reply(self, step: Any) -> httpx2.Response:
        raise AssertionError(f"{self.name}: this fake only answers streamed requests")


class FakeOpenAIGateway(_Gateway):
    """An OpenAI-compatible gateway — ``OpenRouterModel`` (the production
    kind) by default, or a plain ``OpenAIChatModel``."""

    def __init__(
        self,
        name: str,
        steps: list[Any],
        *,
        display_name: str | None = None,
        openrouter: bool = True,
    ) -> None:
        super().__init__(name, steps, display_name)
        self.openrouter = openrouter

    def model(self) -> Any:
        if self.openrouter:
            client = AsyncOpenAI(
                base_url="https://openrouter.ai/api/v1",
                api_key="test-key",
                http_client=self._client(),
                max_retries=0,
            )
            provider = OpenRouterProvider(openai_client=client)
            return self._tag(OpenRouterModel(self.name, provider=provider))
        client = AsyncOpenAI(
            base_url="https://gateway.test/v1",
            api_key="test-key",
            http_client=self._client(),
            max_retries=0,
        )
        return self._tag(OpenAIChatModel(self.name, provider=OpenAIProvider(openai_client=client)))

    def _error_object(self, err: Error) -> dict[str, Any]:
        payload: dict[str, Any] = {"message": err.message}
        if err.code is not _NO_CODE:
            payload["code"] = err.code
        if err.kind is not None:
            payload["type"] = err.kind
        return payload

    def _reply(self, step: Any) -> httpx2.Response:
        if isinstance(step, Error):
            return httpx2.Response(200, json={"error": self._error_object(step)})
        if isinstance(step, Malformed):
            return httpx2.Response(200, json={"unexpected": "not a completion"})
        assert isinstance(step, str), step
        return httpx2.Response(
            200,
            json={
                "id": "gen-1",
                "object": "chat.completion",
                "created": 1,
                "model": self.name,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": step},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    @staticmethod
    def _sse(obj: dict) -> bytes:
        return f"data: {json.dumps(obj)}\n\n".encode()

    def _chunk(self, delta: dict, finish: str | None = None) -> bytes:
        return self._sse(
            {
                "id": "gen-1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": self.name,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
        )

    def _error(self, err: Error | StringError) -> bytes:
        if isinstance(err, StringError):
            return self._sse({"error": err.message})
        return self._sse({"error": self._error_object(err)})

    async def _events(self, step: Any) -> AsyncIterator[bytes]:
        if isinstance(step, Error | StringError):
            yield self._error(step)
            return
        if isinstance(step, Drop) and step.text is None:
            raise _reset()
        text = step.text if isinstance(step, TextThenError | Drop) else step
        yield self._chunk({"role": "assistant", "content": ""})
        for piece in _pieces(text):
            yield self._chunk({"content": piece})
        if isinstance(step, Drop):
            await asyncio.sleep(_PAST_DEBOUNCE_S)
            raise _reset()
        if isinstance(step, TextThenError):
            await asyncio.sleep(_PAST_DEBOUNCE_S)
            yield self._error(step.error)
            return
        yield self._chunk({}, finish="stop")
        yield b"data: [DONE]\n\n"


class FakeAnthropicAPI(_Gateway):
    """The Anthropic Messages API — ``AnthropicModel``. An ``Error``'s
    ``kind`` is the in-stream event's ``error.type`` (``overloaded_error``)."""

    def model(self) -> Any:
        provider = AnthropicProvider(api_key="test-key", http_client=self._client())
        return self._tag(AnthropicModel(self.name, provider=provider))

    @staticmethod
    def _event(name: str, obj: dict) -> bytes:
        return f"event: {name}\ndata: {json.dumps(obj)}\n\n".encode()

    def _error(self, err: Error) -> bytes:
        return self._event(
            "error",
            {"type": "error", "error": {"type": err.kind or "api_error", "message": err.message}},
        )

    async def _events(self, step: Any) -> AsyncIterator[bytes]:
        if isinstance(step, Error):
            yield self._error(step)
            return
        text = step.text if isinstance(step, TextThenError) else step
        yield self._event(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": self.name,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            },
        )
        yield self._event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        )
        for piece in _pieces(text):
            yield self._event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": piece},
                },
            )
        if isinstance(step, TextThenError):
            await asyncio.sleep(_PAST_DEBOUNCE_S)
            yield self._error(step.error)
            return
        yield self._event("content_block_stop", {"type": "content_block_stop", "index": 0})
        yield self._event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 5},
            },
        )
        yield self._event("message_stop", {"type": "message_stop"})
