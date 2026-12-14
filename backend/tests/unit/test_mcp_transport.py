"""``backend.mcp_client.transport`` against fake MCP servers.

The SDK (``mcp``) and CollHive's guard run for real; only the network is fake
(``backend/tests/fixtures/fake_mcp_server.py``, installed at the transport's
one HTTP seam). No database.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging

import httpx
import pytest

import backend.mcp_client.transport as transport
from backend.mcp_client.transport import McpTimeouts, McpTransportError
from backend.tests.fixtures.fake_mcp_server import (
    FakeLegacySseServer,
    FakeMcpServer,
    RpcError,
)

URL = "https://mcp.example.com/mcp"
TIMEOUTS = McpTimeouts(http_s=5.0, total_s=10.0)
TOOLS = [{"name": "search", "inputSchema": {"type": "object"}}]
BODY_MARKER = "SECRET-UPSTREAM-BODY-5"
NOTIFICATION = {
    "jsonrpc": "2.0",
    "method": "notifications/message",
    "params": {"level": "info", "data": BODY_MARKER},
}
PROGRESS = {
    "jsonrpc": "2.0",
    "method": "notifications/progress",
    "params": {"progressToken": 1, "progress": 0.5},
}


async def _list(**kwargs):
    return await transport.list_tools(URL, kwargs.pop("headers", {}), timeouts=TIMEOUTS, **kwargs)


# ---------------------------------------------------------------------------
# Streamable HTTP
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_json_reply_with_the_full_handshake_and_session(monkeypatch):
    fake = FakeMcpServer(tools=TOOLS, session_id="sess-42").install(monkeypatch)

    result = await _list(headers={"Authorization": "Bearer k"})

    assert result == {"tools": TOOLS}
    posts = [h for h in fake.log if h.http_method == "POST"]
    assert [h.rpc_method for h in posts] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
    ]
    init, initialized, listed = posts
    assert init.body["params"]["clientInfo"] == {"name": "CollHive", "version": "1"}
    assert "mcp-session-id" not in init.headers
    # The session id and negotiated version ride on every later request.
    for hit in (initialized, listed):
        assert hit.headers["mcp-session-id"] == "sess-42"
        assert hit.headers["mcp-protocol-version"] == "2025-06-18"
    assert listed.body == {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    # The server's session is ended when the operation closes.
    deletes = [h for h in fake.log if h.http_method == "DELETE"]
    assert len(deletes) == 1 and deletes[0].headers["mcp-session-id"] == "sess-42"
    # Every request carries the caller's own headers.
    assert all(h.headers["authorization"] == "Bearer k" for h in fake.log)


@pytest.mark.asyncio
async def test_the_cursor_is_sent(monkeypatch):
    fake = FakeMcpServer(tools=TOOLS).install(monkeypatch)

    await _list(cursor="page-2")

    assert fake.hits("tools/list")[0].body["params"] == {"cursor": "page-2"}


@pytest.mark.asyncio
async def test_a_server_without_sessions_works(monkeypatch):
    fake = FakeMcpServer(tools=TOOLS, session_id=None).install(monkeypatch)

    assert await _list() == {"tools": TOOLS}
    assert not [h for h in fake.log if h.http_method == "DELETE"]


@pytest.mark.asyncio
async def test_an_sse_reply_with_notifications_before_the_response(monkeypatch):
    fake = FakeMcpServer(
        tools=TOOLS, reply="sse", events_before=[NOTIFICATION, PROGRESS, NOTIFICATION]
    ).install(monkeypatch)

    assert await _list() == {"tools": TOOLS}
    result = await transport.call_tool(URL, {}, "search", {"q": "x"}, timeouts=TIMEOUTS)

    assert result == {"content": [{"type": "text", "text": "called search"}]}
    assert fake.hits("tools/call")[0].body["params"] == {"name": "search", "arguments": {"q": "x"}}


@pytest.mark.asyncio
async def test_a_server_request_inside_the_stream_is_answered(monkeypatch):
    ping = {"jsonrpc": "2.0", "id": "srv-1", "method": "ping"}
    sampling = {"jsonrpc": "2.0", "id": "srv-2", "method": "sampling/createMessage", "params": {}}
    fake = FakeMcpServer(tools=TOOLS, reply="sse", events_before=[ping, sampling]).install(
        monkeypatch
    )

    assert await _list() == {"tools": TOOLS}

    replies = {h.body["id"]: h.body for h in fake.log if h.body and "method" not in h.body}
    assert replies["srv-1"]["result"] == {}
    assert replies["srv-2"]["error"]["code"] == -32601


@pytest.mark.parametrize("reply", ["json", "sse"])
@pytest.mark.asyncio
async def test_a_json_rpc_error_is_an_rpc_error(monkeypatch, reply):
    FakeMcpServer(lambda method, params: RpcError(-32602, "bad arguments"), reply=reply).install(
        monkeypatch
    )

    with pytest.raises(McpTransportError) as exc_info:
        await transport.call_tool(URL, {}, "search", {}, timeouts=TIMEOUTS)

    assert exc_info.value.kind == "rpc"
    assert exc_info.value.rpc_code == -32602
    assert str(exc_info.value) == "bad arguments"


@pytest.mark.asyncio
async def test_a_server_minus_32000_error_is_not_mistaken_for_a_closed_connection(monkeypatch):
    FakeMcpServer(lambda method, params: RpcError(-32000, "boom"), reply="sse").install(monkeypatch)

    with pytest.raises(McpTransportError) as exc_info:
        await transport.call_tool(URL, {}, "search", {}, timeouts=TIMEOUTS)

    assert (exc_info.value.kind, exc_info.value.rpc_code) == ("rpc", -32000)


# ---------------------------------------------------------------------------
# HTTP errors: status and WWW-Authenticate reach the caller, never the body
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_401_carries_the_status_and_www_authenticate(monkeypatch):
    challenge = (
        'Bearer resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource"'
    )
    fake = FakeMcpServer(tools=TOOLS, require_bearer="good", www_authenticate=challenge).install(
        monkeypatch
    )

    with pytest.raises(McpTransportError) as exc_info:
        await _list(headers={"Authorization": "Bearer stale"})

    exc = exc_info.value
    assert (exc.kind, exc.status_code, exc.www_authenticate) == ("http", 401, challenge)
    assert exc.response_headers == {"www-authenticate": challenge}
    assert str(exc) == "HTTP 401: unauthorized"
    # A 401 is never a reason to try the legacy transport.
    assert [h.http_method for h in fake.log] == ["POST"]


@pytest.mark.parametrize("status", [403, 500, 502])
@pytest.mark.asyncio
async def test_an_http_error_on_the_request_itself(monkeypatch, status):
    def handler(method, params):
        return httpx.Response(status, text=f"<html>{BODY_MARKER}</html>")

    fake = FakeMcpServer(handler).install(monkeypatch)

    with pytest.raises(McpTransportError) as exc_info:
        await transport.call_tool(URL, {}, "search", {}, timeouts=TIMEOUTS)

    assert (exc_info.value.kind, exc_info.value.status_code) == ("http", status)
    assert BODY_MARKER not in str(exc_info.value)
    assert "content-type: text/plain" in str(exc_info.value)
    # Not an initialize refusal: no legacy fallback (one session only).
    assert fake.rpc_methods().count("initialize") == 1


@pytest.mark.asyncio
async def test_only_the_json_rpc_message_of_an_error_body_is_kept_and_capped(monkeypatch):
    long_message = "insufficient_scope " + "x" * 500

    def handler(method, params):
        return httpx.Response(
            403,
            json={"error": {"message": long_message, "data": BODY_MARKER}},
            headers={"WWW-Authenticate": 'Bearer error="insufficient_scope", scope="repo"'},
        )

    FakeMcpServer(handler).install(monkeypatch)

    with pytest.raises(McpTransportError) as exc_info:
        await transport.call_tool(URL, {}, "search", {}, timeouts=TIMEOUTS)

    exc = exc_info.value
    assert exc.detail == long_message[:200]
    assert BODY_MARKER not in str(exc)
    assert exc.www_authenticate == 'Bearer error="insufficient_scope", scope="repo"'


# ---------------------------------------------------------------------------
# Invalid answers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_non_json_reply_is_a_protocol_error_naming_the_content_type(monkeypatch):
    FakeMcpServer(
        lambda method, params: httpx.Response(
            200, text=f"<html>{BODY_MARKER}</html>", headers={"content-type": "text/html"}
        )
    ).install(monkeypatch)

    with pytest.raises(McpTransportError) as exc_info:
        await _list()

    assert exc_info.value.kind == "protocol"
    assert str(exc_info.value) == "non-JSON response (content-type: text/html)"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ({"jsonrpc": "2.0", "id": 1, "result": BODY_MARKER}, "result: Input should be an object"),
        ({"jsonrpc": "2.0", "id": 1, "note": BODY_MARKER}, "result: Field required"),
        ([BODY_MARKER], "the response is not a JSON-RPC object"),
    ],
    ids=["result-not-an-object", "no-result", "not-an-object"],
)
@pytest.mark.parametrize("reply", ["json", "sse"])
@pytest.mark.asyncio
async def test_an_invalid_json_rpc_message_names_the_field_never_the_body(
    monkeypatch, message, expected, reply
):
    def handler(method, params):
        if reply == "json":
            return httpx.Response(200, json=message)
        return httpx.Response(
            200,
            content=f"event: message\ndata: {json.dumps(message)}\n\n".encode(),
            headers={"content-type": "text/event-stream"},
        )

    FakeMcpServer(handler).install(monkeypatch)

    with pytest.raises(McpTransportError) as exc_info:
        await _list()

    assert exc_info.value.kind == "protocol"
    assert str(exc_info.value) == expected


@pytest.mark.parametrize("reply", ["json", "sse"])
@pytest.mark.asyncio
async def test_a_response_past_the_size_bound_fails(monkeypatch, reply):
    monkeypatch.setattr(transport, "MCP_MAX_RESPONSE_BYTES", 2048)
    FakeMcpServer(
        lambda method, params: {"content": [{"type": "text", "text": "x" * 4096}]}, reply=reply
    ).install(monkeypatch)

    with pytest.raises(McpTransportError) as exc_info:
        await transport.call_tool(URL, {}, "search", {}, timeouts=TIMEOUTS)

    assert exc_info.value.kind == "protocol"
    assert "exceeded 2048 bytes" in str(exc_info.value)


@pytest.mark.asyncio
async def test_a_reply_stream_that_never_answers_hits_the_operation_deadline(monkeypatch):
    async def endless():
        yield f"event: message\ndata: {json.dumps(PROGRESS)}\n\n".encode()
        await asyncio.sleep(3600)
        yield b""

    FakeMcpServer(
        lambda method, params: httpx.Response(
            200, content=endless(), headers={"content-type": "text/event-stream"}
        )
    ).install(monkeypatch)

    with pytest.raises(McpTransportError) as exc_info:
        await transport.call_tool(
            URL, {}, "search", {}, timeouts=McpTimeouts(http_s=5.0, total_s=0.5)
        )

    assert exc_info.value.kind == "timeout"


@pytest.mark.asyncio
async def test_an_unreachable_server_is_a_transport_error_carrying_the_httpx_error():
    # The suite-wide guard (backend/tests/conftest.py) fails every real
    # request like an unreachable host.
    with pytest.raises(McpTransportError) as exc_info:
        await _list()

    assert exc_info.value.kind == "transport"
    assert isinstance(exc_info.value.transport_error, httpx.ConnectError)


# ---------------------------------------------------------------------------
# The legacy HTTP+SSE transport
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 404, 405])
@pytest.mark.asyncio
async def test_a_legacy_server_is_reached_through_the_fallback(monkeypatch, status):
    fake = FakeLegacySseServer(
        tools=[{"name": "legacy", "inputSchema": {}}], streamable_status=status
    ).install(monkeypatch)

    result = await transport.list_tools(URL, {"Authorization": "Bearer L"}, timeouts=TIMEOUTS)
    called = await transport.call_tool(
        URL, {"Authorization": "Bearer L"}, "legacy", {}, timeouts=TIMEOUTS
    )

    assert result == {"tools": [{"name": "legacy", "inputSchema": {}}]}
    assert called == {"content": [{"type": "text", "text": "legacy called legacy"}]}
    first = fake.log[:4]
    assert [(h.http_method, h.rpc_method) for h in first] == [
        ("POST", "initialize"),  # Streamable HTTP, refused
        ("GET", None),  # the legacy event stream
        ("POST", "initialize"),
        ("POST", "notifications/initialized"),
    ]
    assert first[2].url.endswith(FakeLegacySseServer.ENDPOINT)
    assert all(h.headers["authorization"] == "Bearer L" for h in fake.log)


@pytest.mark.asyncio
async def test_a_failed_fallback_raises_the_original_streamable_error(monkeypatch):
    def not_found(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text=BODY_MARKER)

    monkeypatch.setattr(transport, "_base_transport", lambda: httpx.MockTransport(not_found))

    with pytest.raises(McpTransportError) as exc_info:
        await _list()

    assert (exc_info.value.kind, exc_info.value.status_code) == ("http", 404)
    assert BODY_MARKER not in str(exc_info.value)


@pytest.mark.asyncio
async def test_a_legacy_401_is_not_hidden_behind_the_fallback(monkeypatch):
    FakeLegacySseServer(require_bearer="good").install(monkeypatch)

    with pytest.raises(McpTransportError) as exc_info:
        await _list(headers={"Authorization": "Bearer bad"})

    # The first (Streamable HTTP) attempt is already refused with 401 —
    # never a fallback trigger.
    assert exc_info.value.status_code == 401


# ---------------------------------------------------------------------------
# Identity proxying: each operation sends only its own headers
# ---------------------------------------------------------------------------


class _PerSessionFake(FakeMcpServer):
    """Issues a fresh session id per ``initialize`` and remembers the
    Authorization it was opened with."""

    def __init__(self) -> None:
        super().__init__(session_id=None, delay_s=0.002)
        self._ids = itertools.count(1)
        self.opened_with: dict[str, str | None] = {}

    async def handle(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle(request)
        body = json.loads(request.content) if request.content else None
        if isinstance(body, dict) and body.get("method") == "initialize":
            session = f"s-{next(self._ids)}"
            self.opened_with[session] = request.headers.get("authorization")
            response.headers["mcp-session-id"] = session
        return response


@pytest.mark.asyncio
async def test_concurrent_calls_for_two_users_each_send_only_their_own_authorization(monkeypatch):
    fake = _PerSessionFake().install(monkeypatch)

    async def call(user: str, n: int):
        headers = {"Authorization": f"Bearer token-{user}"}
        return await transport.call_tool(URL, headers, f"tool-{user}", {"n": n}, timeouts=TIMEOUTS)

    results = await asyncio.gather(*(call(user, n) for n in range(10) for user in ("alice", "bob")))

    assert len(results) == 20
    calls = fake.hits("tools/call")
    assert len(calls) == 20
    for hit in calls:
        user = hit.body["params"]["name"].removeprefix("tool-")
        assert hit.headers["authorization"] == f"Bearer token-{user}"
        # The session the call ran in was opened with the same credential.
        assert fake.opened_with[hit.headers["mcp-session-id"]] == f"Bearer token-{user}"
    # Every request of every operation carried exactly one of the two tokens,
    # and each session saw only one.
    by_session: dict[str, set[str]] = {}
    for hit in fake.log:
        if "mcp-session-id" in hit.headers:
            by_session.setdefault(hit.headers["mcp-session-id"], set()).add(
                hit.headers["authorization"]
            )
    assert len(by_session) == 20
    assert all(len(tokens) == 1 for tokens in by_session.values())


# ---------------------------------------------------------------------------
# No upstream body in any log line
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_upstream_body_reaches_the_logs(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    FakeMcpServer(tools=TOOLS, reply="sse", events_before=[NOTIFICATION]).install(monkeypatch)
    await _list()

    FakeMcpServer(
        lambda method, params: httpx.Response(
            200,
            content=f'event: message\ndata: {{"result": "{BODY_MARKER}"}}\n\n'.encode(),
            headers={"content-type": "text/event-stream"},
        )
    ).install(monkeypatch)
    with pytest.raises(McpTransportError):
        await _list()

    FakeMcpServer(lambda method, params: httpx.Response(401, text=BODY_MARKER)).install(monkeypatch)
    with pytest.raises(McpTransportError):
        await _list()

    assert caplog.records, "the run logged something (the capture works)"
    leaked = [r.getMessage() for r in caplog.records if BODY_MARKER in r.getMessage()]
    assert leaked == []


# ---------------------------------------------------------------------------
# Redirects never take the call's headers off the endpoint's origin
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_same_origin_307_is_followed(monkeypatch):
    fake = FakeMcpServer(tools=TOOLS)

    async def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/mcp":
            return httpx.Response(307, headers={"location": "https://mcp.example.com/mcp/"})
        return await fake.transport().handle_async_request(request)

    monkeypatch.setattr(transport, "_base_transport", lambda: httpx.MockTransport(serve))

    assert await _list(headers={"Authorization": "Bearer k"}) == {"tools": TOOLS}
    assert {h.url for h in fake.log if h.http_method == "POST"} == {"https://mcp.example.com/mcp/"}


@pytest.mark.parametrize("status", [301, 302, 307, 308])
@pytest.mark.asyncio
async def test_a_cross_origin_redirect_is_refused_and_never_followed(monkeypatch, status):
    seen: list[str] = []

    async def serve(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(status, headers={"location": "https://evil.example.net/mcp"})

    monkeypatch.setattr(transport, "_base_transport", lambda: httpx.MockTransport(serve))

    with pytest.raises(McpTransportError) as exc_info:
        await _list(headers={"Authorization": "Bearer k"})

    assert (exc_info.value.kind, exc_info.value.status_code) == ("http", status)
    assert all(url.startswith("https://mcp.example.com/") for url in seen)


# ---------------------------------------------------------------------------
# request_sent: whether the operation's own request may have reached the server
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_sent_is_false_when_initialize_fails(monkeypatch):
    FakeMcpServer(require_bearer="good").install(monkeypatch)

    with pytest.raises(McpTransportError) as exc_info:
        await transport.call_tool(URL, {}, "deploy", {}, timeouts=TIMEOUTS)

    assert exc_info.value.request_sent is False


@pytest.mark.asyncio
async def test_request_sent_is_false_when_nothing_connects():
    with pytest.raises(McpTransportError) as exc_info:
        await transport.call_tool(URL, {}, "deploy", {}, timeouts=TIMEOUTS)

    assert exc_info.value.request_sent is False


@pytest.mark.asyncio
async def test_request_sent_is_true_once_the_tools_call_left(monkeypatch):
    FakeMcpServer(lambda method, params: httpx.Response(500)).install(monkeypatch)

    with pytest.raises(McpTransportError) as exc_info:
        await transport.call_tool(URL, {}, "deploy", {}, timeouts=TIMEOUTS)

    assert exc_info.value.request_sent is True


# ---------------------------------------------------------------------------
# Cancellation wins over an error in the same exception group
# ---------------------------------------------------------------------------


class _Request:
    """Stands in for an SDK ``ClientRequest`` (only ``root.method`` is read
    before the streams open) — tests may not import ``mcp`` either."""

    class root:  # noqa: N801
        method = "tools/call"


_REQUEST = _Request()


@pytest.mark.asyncio
async def test_a_cancellation_in_a_group_with_an_error_is_re_raised_not_mapped():
    cancelled = asyncio.CancelledError()

    @contextlib.asynccontextmanager
    async def open_streams(state):
        raise BaseExceptionGroup(
            "torn down", [httpx.ReadError("reset"), cancelled, McpTransportError("rpc", "x")]
        )
        yield  # pragma: no cover

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await transport._attempt(open_streams, TIMEOUTS, _REQUEST)

    assert exc_info.value is cancelled


@pytest.mark.asyncio
async def test_a_group_of_errors_alone_is_still_mapped():
    @contextlib.asynccontextmanager
    async def open_streams(state):
        raise BaseExceptionGroup("failed", [httpx.ReadError("reset")])
        yield  # pragma: no cover

    with pytest.raises(McpTransportError) as exc_info:
        await transport._attempt(open_streams, TIMEOUTS, _REQUEST)

    assert exc_info.value.kind == "transport"


# ---------------------------------------------------------------------------
# Which error a failed legacy fallback reports
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_legacy_failure_after_the_call_left_is_reported_as_itself(monkeypatch):
    fake = FakeLegacySseServer(drop_tools_call=True).install(monkeypatch)

    with pytest.raises(McpTransportError) as exc_info:
        await transport.call_tool(URL, {}, "deploy", {}, timeouts=TIMEOUTS)

    exc = exc_info.value
    assert (exc.kind, exc.status_code) == ("transport", None)  # not "HTTP 405"
    assert exc.request_sent is True
    assert exc.initialized is True
    assert fake.dropped_calls == 1


@pytest.mark.asyncio
async def test_a_legacy_attempt_that_cannot_connect_keeps_the_streamable_404(monkeypatch):
    async def serve(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":  # the legacy event stream
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(404, text=BODY_MARKER)

    monkeypatch.setattr(transport, "_base_transport", lambda: httpx.MockTransport(serve))

    with pytest.raises(McpTransportError) as exc_info:
        await transport.call_tool(URL, {}, "deploy", {}, timeouts=TIMEOUTS)

    exc = exc_info.value
    assert (exc.kind, exc.status_code) == ("http", 404)
    assert exc.request_sent is False
    assert BODY_MARKER not in str(exc)
