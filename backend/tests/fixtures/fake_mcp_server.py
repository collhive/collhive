"""Fake MCP servers for the real ``backend.mcp_client.transport``.

The transport runs for real — the official ``mcp`` SDK's Streamable HTTP and
legacy HTTP+SSE clients, CollHive's guard, size bound and error mapping. Only
the network is fake: ``install`` replaces ``backend.mcp_client.transport._base_transport``
(the one seam, which every operation's ``httpx`` client is built on) with an
``httpx.MockTransport`` serving this fake. Nothing else in the process is
touched, and no socket is opened.

``FakeMcpServer`` speaks Streamable HTTP: ``initialize`` (with an
``Mcp-Session-Id`` it then requires on every later request, when
*session_id* is set), a ``202`` to every notification, ``405`` to the
optional GET stream, and each other request answered by *handler* as a JSON
body (``reply="json"``) or an SSE stream (``reply="sse"``) — in which
*events_before* (notifications, or anything else) are sent before the
response.

*handler(method, params)* returns a JSON-RPC ``result`` value, an
``RpcError`` (sent as a JSON-RPC error — inside the SSE stream in SSE mode),
or an ``httpx.Response`` sent as-is. The default answers ``tools/list``
with *tools* and ``tools/call`` with a text result naming the tool.

*require_bearer* answers 401 (with *www_authenticate*, and a JSON-RPC
error body carrying *refusal_message*) to any request without
``Authorization: Bearer <require_bearer>`` — including ``initialize``.
*delay_s* is slept before answering every HTTP request (a simulated round
trip).

``FakeLegacySseServer`` speaks only the legacy HTTP+SSE transport: a POST to
its URL is refused with *streamable_status* (405 by default — what makes the
transport fall back), the GET opens the event stream naming the POST
endpoint, and each request POSTed there is answered on that stream.
*drop_tools_call* makes the connection drop (``httpx.ReadError``) right after
a ``tools/call`` POST arrives, counted in ``dropped_calls``.

Every HTTP request is recorded in ``log`` (``Hit``) — the JSON-RPC method,
the headers, the URL.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

import backend.mcp_client.transport as transport_module

PROTOCOL_VERSION = "2025-06-18"


@dataclass
class RpcError:
    code: int
    message: str
    data: Any = None


@dataclass
class Hit:
    http_method: str
    url: str
    headers: dict[str, str]
    body: dict | None
    rpc_method: str | None = field(init=False)

    def __post_init__(self) -> None:
        self.rpc_method = self.body.get("method") if isinstance(self.body, dict) else None


def _sse(messages: list[dict]) -> bytes:
    return b"".join(f"event: message\ndata: {json.dumps(m)}\n\n".encode() for m in messages)


def _rpc_error(request_id: Any, error: RpcError) -> dict:
    payload: dict[str, Any] = {"code": error.code, "message": error.message}
    if error.data is not None:
        payload["data"] = error.data
    return {"jsonrpc": "2.0", "id": request_id, "error": payload}


def _initialize_result() -> dict:
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "fake-mcp", "version": "1"},
    }


async def _chunks(body: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(body), 1024):
        yield body[start : start + 1024]


def _streamed(response: httpx.Response) -> httpx.Response:
    """*response* with its body as an unread stream, as off a real socket —
    so the transport's streaming reads (and its size bound) see it."""
    if not hasattr(response, "_content"):  # already a stream
        return response
    headers = [(k, v) for k, v in response.headers.multi_items() if k != "content-length"]
    return httpx.Response(response.status_code, headers=headers, content=_chunks(response.content))


class _Installable:
    def transport(self) -> httpx.MockTransport:
        async def serve(request: httpx.Request) -> httpx.Response:
            return _streamed(await self.handle(request))  # type: ignore[attr-defined]

        return httpx.MockTransport(serve)

    def install(self, monkeypatch):
        monkeypatch.setattr(transport_module, "_base_transport", self.transport)
        return self


class FakeMcpServer(_Installable):
    def __init__(
        self,
        handler: Callable[[str, dict], Any] | None = None,
        *,
        tools: list[dict] | None = None,
        reply: Literal["json", "sse"] = "json",
        session_id: str | None = "fake-session-1",
        events_before: list[dict] | None = None,
        require_bearer: str | None = None,
        www_authenticate: str | None = None,
        refusal_message: str = "unauthorized",
        delay_s: float = 0.0,
    ) -> None:
        self._handler = handler
        self._tools = tools if tools is not None else []
        self._reply = reply
        self._session_id = session_id
        self._events_before = events_before or []
        self._require_bearer = require_bearer
        self._www_authenticate = www_authenticate
        self._refusal_message = refusal_message
        self._delay_s = delay_s
        self.log: list[Hit] = []

    # -- what the fake saw ---------------------------------------------------

    def rpc_methods(self) -> list[str | None]:
        return [hit.rpc_method for hit in self.log if hit.http_method == "POST"]

    def hits(self, rpc_method: str) -> list[Hit]:
        return [hit for hit in self.log if hit.rpc_method == rpc_method]

    # -- answering -------------------------------------------------------------

    def default_handler(self, method: str, params: dict) -> Any:
        if method == "tools/list":
            return {"tools": self._tools}
        if method == "tools/call":
            return {"content": [{"type": "text", "text": f"called {params.get('name')}"}]}
        return RpcError(-32601, f"no method {method}")

    def answer(self, method: str, params: dict, request: httpx.Request) -> Any:
        """One request's answer — overridden by ``FakeToolsListServer``."""
        handler = self._handler or self.default_handler
        return handler(method, params)

    def refusal(self) -> httpx.Response:
        headers = {}
        if self._www_authenticate is not None:
            headers["WWW-Authenticate"] = self._www_authenticate
        return httpx.Response(
            401,
            json={
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32001, "message": self._refusal_message},
            },
            headers=headers,
        )

    def authorised(self, request: httpx.Request) -> bool:
        return self._require_bearer is None or (
            request.headers.get("authorization") == f"Bearer {self._require_bearer}"
        )

    def record(self, request: httpx.Request, body: dict | None) -> Hit:
        hit = Hit(request.method, str(request.url), dict(request.headers), body)
        self.log.append(hit)
        return hit

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.record(request, body)
        if self._delay_s:
            await asyncio.sleep(self._delay_s)
        if not self.authorised(request):
            return self.refused(request, body)
        if request.method == "GET":
            return httpx.Response(405)
        if request.method == "DELETE":
            return httpx.Response(200)
        assert isinstance(body, dict), "a POST carries one JSON-RPC message"
        method = body.get("method")
        if method == "initialize":
            headers = {"content-type": "application/json"}
            if self._session_id is not None:
                headers["mcp-session-id"] = self._session_id
            return httpx.Response(
                200,
                content=json.dumps(
                    {"jsonrpc": "2.0", "id": body["id"], "result": _initialize_result()}
                ).encode(),
                headers=headers,
            )
        if self._session_id is not None and (
            request.headers.get("mcp-session-id") != self._session_id
        ):
            return httpx.Response(400, json={"error": {"code": -32600, "message": "no session"}})
        if "id" not in body:  # a notification (or a response to a server request)
            return httpx.Response(202)
        answer = self.answer(method, body.get("params") or {}, request)
        if isinstance(answer, httpx.Response):
            return answer
        if isinstance(answer, RpcError):
            message = _rpc_error(body["id"], answer)
        else:
            message = {"jsonrpc": "2.0", "id": body["id"], "result": answer}
        if self._reply == "sse":
            return httpx.Response(
                200,
                content=_sse([*self._events_before, message]),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(200, json=message)

    def refused(self, request: httpx.Request, body: dict | None) -> httpx.Response:
        return self.refusal()


class FakeLegacySseServer(_Installable):
    """The legacy HTTP+SSE transport only (see the module docstring)."""

    ENDPOINT = "/messages?session_id=legacy-1"

    def __init__(
        self,
        handler: Callable[[str, dict], Any] | None = None,
        *,
        tools: list[dict] | None = None,
        streamable_status: int = 405,
        require_bearer: str | None = None,
        drop_tools_call: bool = False,
    ) -> None:
        self._handler = handler
        self._tools = tools if tools is not None else []
        self._streamable_status = streamable_status
        self._require_bearer = require_bearer
        self._queue: asyncio.Queue[dict | None] = asyncio.Queue()
        self._drop_tools_call = drop_tools_call
        self.dropped_calls = 0
        self.log: list[Hit] = []

    def _answer(self, method: str, params: dict) -> Any:
        if self._handler is not None:
            return self._handler(method, params)
        if method == "tools/list":
            return {"tools": self._tools}
        if method == "tools/call":
            return {"content": [{"type": "text", "text": f"legacy called {params.get('name')}"}]}
        return RpcError(-32601, f"no method {method}")

    async def _events(self) -> AsyncIterator[bytes]:
        yield f"event: endpoint\ndata: {self.ENDPOINT}\n\n".encode()
        while True:
            message = await self._queue.get()
            if message is None:
                return
            yield _sse([message])

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.log.append(Hit(request.method, str(request.url), dict(request.headers), body))
        if self._require_bearer is not None and (
            request.headers.get("authorization") != f"Bearer {self._require_bearer}"
        ):
            return httpx.Response(401, headers={"WWW-Authenticate": 'Bearer realm="legacy"'})
        if request.method == "GET":
            return httpx.Response(
                200, content=self._events(), headers={"content-type": "text/event-stream"}
            )
        if request.method == "POST" and request.url.path != "/messages":
            return httpx.Response(self._streamable_status)
        if request.method == "DELETE":
            return httpx.Response(405)
        assert isinstance(body, dict)
        if self._drop_tools_call and body.get("method") == "tools/call":
            # The call reached the server; the connection drops before 202.
            self.dropped_calls += 1
            raise httpx.ReadError("connection reset by peer", request=request)
        if "id" in body and "method" in body:
            if body["method"] == "initialize":
                message = {"jsonrpc": "2.0", "id": body["id"], "result": _initialize_result()}
            else:
                answer = self._answer(body["method"], body.get("params") or {})
                message = (
                    _rpc_error(body["id"], answer)
                    if isinstance(answer, RpcError)
                    else {"jsonrpc": "2.0", "id": body["id"], "result": answer}
                )
            await self._queue.put(message)
        return httpx.Response(202, text="Accepted")
