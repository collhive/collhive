"""A real OpenAI-compatible chat model whose provider answers from a script
JSON bodies or ``text/event-stream`` ones, each with its own
``finish_reason`` — so a cut-off answer (``length`` with text) goes through the
real SDK and pydantic-ai code, streaming and not. A step may also be the
string ``"drop"``: an SSE reply whose connection breaks after its first chunk.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx
from openai import AsyncOpenAI
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider


@dataclass
class Reply:
    text: str
    finish_reason: str = "stop"
    completion_tokens: int = 7


def _chunk(model: str, delta: dict, finish: str | None, usage: dict | None = None) -> bytes:
    body = {
        "id": "x",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    if usage is not None:
        body["usage"] = usage
    return f"data: {json.dumps(body)}\n\n".encode()


class _Transport(httpx.AsyncBaseTransport):
    """``httpx.MockTransport`` reads a reply whole before returning it; a
    reply that breaks mid-stream needs the body left unread."""

    def __init__(self, handler) -> None:
        self._handler = handler

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        return self._handler(request)


class _DroppingStream(httpx.AsyncByteStream):
    def __init__(self, *parts: bytes) -> None:
        self.parts = parts

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for part in self.parts:
            yield part
            # `stream_text` flushes its delta buffer on a timer; give it one.
            await asyncio.sleep(0.15)
        raise httpx.ReadError("connection dropped")


def wire_model(name: str, steps: list[Reply | str], requests: list[dict]) -> OpenAIChatModel:
    """A model answering its n-th request with ``steps[n]`` (the last one
    repeats); *requests* collects the JSON bodies sent."""
    remaining = list(steps)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        step = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        usage = {"prompt_tokens": 3, "completion_tokens": 7, "total_tokens": 10}
        stream = bool(body.get("stream"))
        if step == "drop":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_DroppingStream(
                    _chunk(name, {"role": "assistant", "content": ""}, None),
                    _chunk(name, {"content": "Half"}, None),
                    _chunk(name, {"content": " an answer"}, None),
                ),
            )
        assert isinstance(step, Reply)
        usage["completion_tokens"] = step.completion_tokens
        if not stream:
            return httpx.Response(
                200,
                json={
                    "id": "x",
                    "object": "chat.completion",
                    "created": 0,
                    "model": name,
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": step.finish_reason,
                            "message": {"role": "assistant", "content": step.text},
                        }
                    ],
                    "usage": usage,
                },
            )
        words = step.text.split(" ")
        pieces = [w + (" " if i < len(words) - 1 else "") for i, w in enumerate(words)]
        out = _chunk(name, {"role": "assistant", "content": ""}, None)
        for piece in pieces:
            out += _chunk(name, {"content": piece}, None)
        out += _chunk(name, {}, step.finish_reason)
        out += _chunk(name, {}, None, usage={**usage}).replace(
            b'"choices": [{"index": 0, "delta": {}, "finish_reason": null}]', b'"choices": []'
        )
        out += b"data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=out)

    return OpenAIChatModel(
        name,
        provider=OpenAIProvider(
            openai_client=AsyncOpenAI(
                base_url="http://example.invalid/v1",
                api_key="k",
                max_retries=0,
                http_client=httpx.AsyncClient(transport=_Transport(handler)),
            )
        ),
    )
