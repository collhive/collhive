"""``backend.mcp_client.client.call_tool``'s policy over the real transport.

The circuit breaker, the retry rules (a failure retried only while the
``tools/call`` provably never left — a refused connection, a failed
``initialize``; never after it was sent; a 4xx never),
error sanitising and ``isError`` are unchanged by the move onto
the ``mcp`` SDK; and an upstream 401/403 still reaches
``backend.oauth.runtime`` with its status and ``WWW-Authenticate`` header, so
the token refresh and the insufficient-scope consent still trigger. Only the
network is fake (``backend/tests/fixtures/fake_mcp_server.py``). No database:
the runtime's token and audit collaborators are patched where it imports them.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import backend.mcp_client.client as client
import backend.mcp_client.transport as transport
from backend.db.models.configuration import McpServer
from backend.mcp_client.client import CircuitOpenError, McpCallError
from backend.oauth.consent import OAuthConsentRequired
from backend.oauth.runtime import call_mcp_tool_with_auth
from backend.tests.fixtures.fake_mcp_server import FakeLegacySseServer, FakeMcpServer, RpcError

URL = "https://mcp.example.com/mcp"
BODY_MARKER = "SECRET-UPSTREAM-BODY-5"


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    monkeypatch.setattr(client, "_RETRY_DELAYS", (0.0, 0.0))


def _server_name() -> str:
    return f"srv-{uuid.uuid4().hex[:8]}"  # a fresh circuit breaker per test


def _calls(fake: FakeMcpServer) -> int:
    return len(fake.hits("tools/call"))


@pytest.mark.asyncio
async def test_a_successful_call_returns_the_result(monkeypatch):
    FakeMcpServer(reply="sse").install(monkeypatch)

    result = await client.call_tool(URL, _server_name(), "search", {"q": 1})

    assert result == {"content": [{"type": "text", "text": "called search"}]}


def _install_with_faults(monkeypatch, fake: FakeMcpServer, fault) -> list[str]:
    """Serve *fake*, but let *fault(rpc_method, n)* — n counting that
    method's requests from 0 — replace a request's handling: return an
    ``httpx.Response`` to send instead, raise an ``httpx`` error, or return
    ``None`` to pass the request on to the fake. Returns the JSON-RPC method
    of every request that LEFT (reached the fault seam), in order."""
    inner = fake.transport()
    seen: dict[str, int] = {}
    left: list[str] = []

    async def serve(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        method = body.get("method", request.method) if isinstance(body, dict) else request.method
        n = seen.get(method, 0)
        seen[method] = n + 1
        left.append(method)
        replacement = fault(method, n, request)
        if replacement is not None:
            return replacement
        return await inner.handle_async_request(request)

    monkeypatch.setattr(transport, "_base_transport", lambda: httpx.MockTransport(serve))
    return left


# ---------------------------------------------------------------------------
# Retries: only while the tools/call provably never left
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_5xx_on_the_tools_call_itself_is_not_retried_but_counted(monkeypatch):
    """The server got the call and failed answering it — the tool may have
    run. Not re-sent (it used to be, twice)."""
    name = _server_name()
    fake = FakeMcpServer(lambda m, p: httpx.Response(503, text=BODY_MARKER)).install(monkeypatch)

    with pytest.raises(McpCallError) as exc_info:
        await client.call_tool(URL, name, "deploy", {})

    assert _calls(fake) == 1
    assert exc_info.value.status_code == 503
    assert str(exc_info.value) == f"MCP server {name!r} returned 503"
    assert BODY_MARKER not in str(exc_info.value)
    assert len(client._circuit_breakers[name].failures) == 1


@pytest.mark.asyncio
async def test_a_timeout_after_the_tools_call_was_sent_is_not_retried(monkeypatch):
    """A slow mutating tool (a deploy, a payment) must run at most once."""
    name = _server_name()
    monkeypatch.setattr(client, "MCP_TOOL_CALL_TOTAL_TIMEOUT_S", 0.5)

    async def never_answers():
        yield b": keep-alive\n\n"
        await asyncio.sleep(3600)
        yield b""

    fake = FakeMcpServer(
        lambda m, p: httpx.Response(
            200, content=never_answers(), headers={"content-type": "text/event-stream"}
        )
    ).install(monkeypatch)

    with pytest.raises(McpCallError) as exc_info:
        await client.call_tool(URL, name, "deploy", {})

    assert _calls(fake) == 1
    assert "took longer than 0.5s" in str(exc_info.value)
    assert len(client._circuit_breakers[name].failures) == 1


@pytest.mark.asyncio
async def test_a_connection_dropped_after_the_tools_call_was_sent_is_not_retried(monkeypatch):
    name = _server_name()
    fake = FakeMcpServer()

    def fault(method, n, request):
        if method == "tools/call":
            raise httpx.ReadError("connection reset by peer", request=request)
        return None

    left = _install_with_faults(monkeypatch, fake, fault)

    with pytest.raises(McpCallError, match="transport failure"):
        await client.call_tool(URL, name, "deploy", {})

    assert left.count("tools/call") == 1
    assert len(client._circuit_breakers[name].failures) == 1


@pytest.mark.asyncio
async def test_a_refused_connection_is_retried():
    name = _server_name()
    # The suite-wide guard fails every real request like an unreachable host
    # (httpx.ConnectError): nothing ever left.
    with pytest.raises(McpCallError, match="failed after 3 attempts"):
        await client.call_tool(URL, name, "search", {})
    assert len(client._circuit_breakers[name].failures) == 3


@pytest.mark.asyncio
async def test_a_connect_failure_on_the_tools_call_post_is_retried(monkeypatch):
    """A refused connection for the tools/call POST itself: not one byte
    left, so the retry is safe."""
    fake = FakeMcpServer()

    def fault(method, n, request):
        if method == "tools/call" and n == 0:
            raise httpx.ConnectError("connection refused", request=request)
        return None

    left = _install_with_faults(monkeypatch, fake, fault)

    result = await client.call_tool(URL, _server_name(), "search", {})

    assert result == {"content": [{"type": "text", "text": "called search"}]}
    assert left.count("tools/call") == 2
    assert _calls(fake) == 1  # the tool ran once


@pytest.mark.parametrize(
    "failure",
    ["5xx", "dropped"],
)
@pytest.mark.asyncio
async def test_an_initialize_failure_is_retried(monkeypatch, failure):
    """The handshake failed before the tools/call was ever sent."""
    name = _server_name()
    fake = FakeMcpServer()

    def fault(method, n, request):
        if method == "initialize" and n == 0:
            if failure == "5xx":
                return httpx.Response(502)
            raise httpx.ReadError("connection reset by peer", request=request)
        return None

    left = _install_with_faults(monkeypatch, fake, fault)

    result = await client.call_tool(URL, name, "search", {})

    assert result == {"content": [{"type": "text", "text": "called search"}]}
    assert left.count("initialize") == 2
    assert _calls(fake) == 1
    assert len(client._circuit_breakers[name].failures) == 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
@pytest.mark.asyncio
async def test_a_4xx_is_never_retried_and_carries_its_status(monkeypatch, status):
    name = _server_name()
    fake = FakeMcpServer(
        lambda m, p: httpx.Response(
            status, json={"error": {"message": "nope"}}, headers={"WWW-Authenticate": "Bearer"}
        )
    ).install(monkeypatch)

    with pytest.raises(McpCallError) as exc_info:
        await client.call_tool(URL, name, "search", {})

    exc = exc_info.value
    assert _calls(fake) == 1
    assert exc.status_code == status
    assert exc.response_headers == {"www-authenticate": "Bearer"}
    assert str(exc) == f"MCP server {name!r} returned {status}: nope"
    assert client._circuit_breakers[name].failures == []


@pytest.mark.asyncio
async def test_a_json_rpc_error_is_not_retried(monkeypatch):
    name = _server_name()
    fake = FakeMcpServer(lambda m, p: RpcError(-32602, "bad args"), reply="sse").install(
        monkeypatch
    )

    with pytest.raises(McpCallError) as exc_info:
        await client.call_tool(URL, name, "search", {})

    assert _calls(fake) == 1
    assert str(exc_info.value) == f"MCP JSON-RPC error from {name!r}/'search': bad args"
    assert exc_info.value.status_code is None


@pytest.mark.asyncio
async def test_is_error_raises_with_the_tool_text(monkeypatch):
    name = _server_name()
    FakeMcpServer(
        lambda m, p: {"isError": True, "content": [{"type": "text", "text": "rate limited"}]}
    ).install(monkeypatch)

    with pytest.raises(McpCallError) as exc_info:
        await client.call_tool(URL, name, "search", {})

    assert str(exc_info.value) == f"MCP tool error from {name!r}/'search': rate limited"


@pytest.mark.asyncio
async def test_an_invalid_answer_is_not_retried_and_never_quotes_the_body(monkeypatch):
    fake = FakeMcpServer(
        lambda m, p: httpx.Response(200, text=BODY_MARKER, headers={"content-type": "text/html"})
    ).install(monkeypatch)

    with pytest.raises(McpCallError) as exc_info:
        await client.call_tool(URL, _server_name(), "search", {})

    assert _calls(fake) == 1
    assert "non-JSON response (content-type: text/html)" in str(exc_info.value)
    assert BODY_MARKER not in str(exc_info.value)


@pytest.mark.asyncio
async def test_the_circuit_opens_after_five_failures_and_fast_fails(monkeypatch):
    name = _server_name()
    fake = FakeMcpServer(lambda m, p: httpx.Response(500)).install(monkeypatch)

    for _ in range(5):  # a 5xx on the tools/call: one attempt each, each counted
        with pytest.raises(McpCallError):
            await client.call_tool(URL, name, "search", {})
    assert _calls(fake) == 5
    assert client._circuit_breakers[name].open_until > 0

    with pytest.raises(CircuitOpenError):
        await client.call_tool(URL, name, "search", {})
    assert _calls(fake) == 5


@pytest.mark.asyncio
async def test_failures_before_send_open_the_circuit_too():
    name = _server_name()
    with pytest.raises(McpCallError):
        await client.call_tool(URL, name, "search", {})  # 3 refused connections
    with pytest.raises(McpCallError):
        # The 5th failure opens it; the circuit is checked when a call
        # starts, so this call still makes its own 3 attempts (unchanged).
        await client.call_tool(URL, name, "search", {})
    with pytest.raises(CircuitOpenError):
        await client.call_tool(URL, name, "search", {})


# ---------------------------------------------------------------------------
# 401 / 403 + WWW-Authenticate still drive the OAuth runtime (consent, refresh)
# ---------------------------------------------------------------------------


def _oauth_server() -> McpServer:
    return McpServer(
        id=uuid.uuid4(),
        display_name=f"GitHub {uuid.uuid4().hex[:8]}",
        base_url=URL,
        auth_type="oauth",
        oauth_scopes=["read"],
    )


class _NoTransactionDb:
    """A session stand-in with no open transaction (a tool call
    ends its caller's transaction before it waits on the upstream)."""

    def in_transaction(self) -> bool:
        return False


@pytest.mark.asyncio
async def test_a_401_refreshes_the_token_and_retries_with_the_new_one(monkeypatch):
    fake = FakeMcpServer(
        require_bearer="tok-2",
        www_authenticate='Bearer error="invalid_token"',
        reply="sse",
    ).install(monkeypatch)

    with patch(
        "backend.oauth.runtime.get_or_refresh_token",
        new=AsyncMock(side_effect=[("tok-1", "ok"), ("tok-2", "ok")]),
    ) as get_token:
        result = await call_mcp_tool_with_auth(
            _NoTransactionDb(), uuid.uuid4(), _oauth_server(), "t", {}
        )

    assert result == {"content": [{"type": "text", "text": "called t"}]}
    assert get_token.await_count == 2
    # The refused operation used tok-1 (refused at initialize); the retry
    # ran entirely on tok-2.
    assert fake.log[0].headers["authorization"] == "Bearer tok-1"
    assert [h.headers["authorization"] for h in fake.hits("tools/call")] == ["Bearer tok-2"]


@pytest.mark.asyncio
async def test_a_403_insufficient_scope_asks_for_consent_naming_the_scopes(monkeypatch):
    FakeMcpServer(
        lambda m, p: httpx.Response(
            403,
            json={"error": {"message": "insufficient_scope"}},
            headers={"WWW-Authenticate": 'Bearer error="insufficient_scope", scope="repo gist"'},
        )
    ).install(monkeypatch)

    with (
        patch(
            "backend.oauth.runtime.get_or_refresh_token",
            new=AsyncMock(return_value=("tok-1", "ok")),
        ),
        patch("backend.oauth.runtime.write_audit_oauth_event", new=AsyncMock()) as audit,
        pytest.raises(OAuthConsentRequired) as exc_info,
    ):
        await call_mcp_tool_with_auth(_NoTransactionDb(), uuid.uuid4(), _oauth_server(), "t", {})

    assert exc_info.value.reason == "insufficient_scope"
    payload = audit.await_args.args[5]
    assert payload["missing_scopes"] == ["repo", "gist"]


@pytest.mark.asyncio
async def test_a_legacy_call_dropped_after_it_left_is_not_retried(monkeypatch):
    """The legacy fallback's own failure after the tools/call left reaches
    the policy with request_sent=True — never re-sent."""
    name = _server_name()
    fake = FakeLegacySseServer(drop_tools_call=True).install(monkeypatch)

    with pytest.raises(McpCallError) as exc_info:
        await client.call_tool(URL, name, "deploy", {})

    assert fake.dropped_calls == 1
    assert "transport failure" in str(exc_info.value)
    # The name is random hex and can contain "405" by chance; look past it.
    assert "405" not in str(exc_info.value).replace(name, "")
    assert len(client._circuit_breakers[name].failures) == 1
