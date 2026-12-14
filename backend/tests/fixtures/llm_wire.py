"""A scripted LLM provider on the wire.

The httpx / httpx2 connection transport (``AsyncHTTPTransport.
handle_async_request``) is patched to answer from a queue, so every request
an SDK — and CollHive's retrying transport around it — makes is counted, with
the real SDK, pydantic-ai and transport code running in between. The
transport's wait (``retry_transport._sleep``) is recorded instead of slept.

``backend/tests/conftest.py`` registers the ``wire`` and ``waits`` fixtures
suite-wide; a test requests them by name.
"""

from __future__ import annotations

import json

import httpx
import httpx2
import pytest

from backend.providers import retry_transport

URL = "https://provider.example/v1"
ERROR = {"error": {"message": "busy", "type": "rate_limit_error", "code": 429}}


def completion(text: str = "ok") -> dict:
    return {
        "id": "c1",
        "object": "chat.completion",
        "created": 0,
        "model": "m",
        "provider": "openai",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


class Wire:
    """A scripted provider: each request takes the next ``(status, body,
    headers)`` — or an exception to raise — from the queue; the last one
    repeats once the queue runs out."""

    def __init__(self) -> None:
        self.queue: list = []
        self.requests: list[str] = []

    def script(self, *items) -> None:
        self.queue = list(items)

    def _next(self):
        return self.queue.pop(0) if len(self.queue) > 1 else self.queue[0]

    def respond(self, lib, request):
        self.requests.append(str(request.url))
        if len(self.requests) > 25:  # a runaway retry loop fails, never hangs
            raise RuntimeError("runaway: more than 25 requests")
        item = self._next()
        if isinstance(item, BaseException):
            raise item
        status, body, headers = item
        return lib.Response(
            status,
            content=json.dumps(body).encode(),
            headers={"content-type": "application/json", **(headers or {})},
            request=request,
        )


@pytest.fixture
def wire(monkeypatch) -> Wire:
    w = Wire()

    async def _httpx2(self, request):  # noqa: ARG001
        return w.respond(httpx2, request)

    async def _httpx(self, request):  # noqa: ARG001
        return w.respond(httpx, request)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _httpx2)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _httpx)
    return w


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    """The transport's sleeps, recorded instead of slept."""
    slept: list[float] = []

    async def _record(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(retry_transport, "_sleep", _record)
    return slept


@pytest.fixture
def one_retry_test_doubles(monkeypatch) -> None:
    """Run every UNTAGGED model (a ``FunctionModel``/``TestModel`` test
    double) with ONE retry instead of the column default (3).

    For the engine tests written, whose scripts describe
    "an attempt, its one retry, then the backup": they test the walk, the
    regeneration and the trace, not the count, which ``test_retry_budget.py``
    covers. A model built by ``_build_model`` keeps its own settings."""
    from backend.agents import llm
    from backend.providers.retry_policy import (
        RetryPolicy,
        RetrySettings,
        retry_policy_of,
    )

    one = RetryPolicy(RetrySettings(max_retries=1))

    def _policy(model):
        return retry_policy_of(model) if _tagged(model) else one

    monkeypatch.setattr(llm, "retry_policy_of", _policy)


def _tagged(model) -> bool:
    from backend.providers.retry_policy import _ATTR, RetryPolicy

    return isinstance(getattr(model, _ATTR, None), RetryPolicy)
