"""A fake MCP ``tools/list`` upstream for the real ``fetch_manifest``.

Most tests patch ``fetch_manifest`` itself, which skips its validation. A
test that must exercise what ``fetch_manifest`` accepts or rejects — the
``ListToolsResult`` validation, ``nextCursor`` pagination — installs this
instead: the real ``fetch_manifest`` and the real MCP transport (the ``mcp``
SDK) run, only the network is fake — a Streamable HTTP MCP
server (``backend.tests.fixtures.fake_mcp_server.FakeMcpServer``) installed
at ``backend.mcp_client.transport``'s one HTTP seam; any other ``httpx`` client in
the process is untouched.

    server = FakeToolsListServer([{"tools": [...]}])
    server.install(monkeypatch)
    manifest = await fetch_manifest("https://mcp.example.com")
    server.requests  # the decoded tools/list request bodies, in order

*answers* is either a list (one per ``tools/list`` request, in order; each a
``result`` value wrapped in a JSON-RPC envelope, or an ``httpx.Response``
sent as-is) or a callable taking the decoded request body and returning the
same. The MCP handshake around each page (``initialize``, the
``initialized`` notification, the session id) is answered by the fake
itself and is not an answer.
*delays* maps a ``tools/list`` request's 0-based index to seconds the fake
sleeps before answering it (for the whole-fetch deadline).
*require_bearer* makes the fake behave like a hosted MCP that
needs auth even for ``tools/list``: a request without
``Authorization: Bearer <require_bearer>`` gets a 401 — the operation's
``initialize`` is refused, so ``tools/list`` is never sent.

``requests`` / ``urls`` / ``headers`` record each ``tools/list`` request and
each request refused for auth (one per refused operation), in order — what
the earlier fake recorded for its single POST per page.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx

from backend.tests.fixtures.fake_mcp_server import FakeMcpServer

Answer = Any  # a JSON-RPC `result` value, or an httpx.Response sent as-is


class _HttpxWithFakeTransport:
    """Stands in for the ``httpx`` module inside one module only (e.g.
    ``backend.oauth.discovery``): its clients use *transport*."""

    def __init__(self, transport: httpx.MockTransport) -> None:
        self._transport = transport

    def __getattr__(self, name: str) -> Any:
        return getattr(httpx, name)

    def AsyncClient(self, *args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = self._transport
        return httpx.AsyncClient(*args, **kwargs)


class FakeToolsListServer(FakeMcpServer):
    def __init__(
        self,
        answers: list[Answer] | Callable[[dict], Answer],
        *,
        delays: dict[int, float] | None = None,
        require_bearer: str | None = None,
    ) -> None:
        super().__init__(require_bearer=require_bearer)
        self._answers = answers
        self._delays = delays or {}
        self.requests: list[dict] = []
        self.urls: list[str] = []
        self.headers: list[dict[str, str]] = []

    def _note(self, request: httpx.Request, body: dict | None) -> None:
        self.requests.append(body if body is not None else {})
        self.urls.append(str(request.url))
        self.headers.append(dict(request.headers))

    def refused(self, request: httpx.Request, body: dict | None) -> httpx.Response:
        self._note(request, body)
        return httpx.Response(401, json={"error": "unauthorized"})

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        is_list = isinstance(body, dict) and body.get("method") == "tools/list"
        if is_list and self.authorised(request):
            self._note(request, body)
            delay = self._delays.get(len(self.requests) - 1)
            if delay:
                await asyncio.sleep(delay)
        return await super().handle(request)

    def answer(self, method: str, params: dict, request: httpx.Request) -> Any:
        if method != "tools/list":
            return super().answer(method, params, request)
        body = self.requests[-1]
        if callable(self._answers):
            return self._answers(body)
        index = len(self.requests) - 1
        if index >= len(self._answers):
            return httpx.Response(500, json={"error": "fake server: no answer queued"})
        return self._answers[index]
