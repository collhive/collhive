"""The MCP wire protocol — the ONLY module that imports the ``mcp`` SDK.

Every MCP protocol exchange CollHive makes with a remote server goes through
this module: one ``tools/list`` page (``list_tools``) or one ``tools/call``
(``call_tool``). It knows nothing about users, personas, skills or the
database — the caller hands it a URL and the headers for THIS call, and gets
back the raw JSON-RPC ``result`` dict or one ``McpTransportError``. Policy
lives above it: pagination and validation in ``backend.mcp_client.manifest``, the
circuit breaker and retries in ``backend.mcp_client.client``.

How one operation runs:

- **A fresh session per operation** with that call's own headers — never a
  pooled or shared authenticated client or session (identity proxying). Each operation builds its
  own ``httpx.AsyncClient`` with the caller's headers, opens an SDK session, runs ``initialize`` +
  ``notifications/initialized`` (protocol-version negotiation, the
  ``Mcp-Session-Id`` header), sends the one request, and closes (a ``DELETE``
  ends the server's session when it issued one). That costs extra round
  trips per operation — accepted; pooling per (server, user) is a
  possible later optimisation.
- **Streamable HTTP first**, via the SDK: a JSON or an SSE reply (any number
  of events; notifications before the response are fine), a ``202`` to a
  notification, the session id echoed on every later request.
- **The legacy HTTP+SSE transport as a fallback** (the MCP spec's own
  backwards-compatibility rule, 2025-03-26): only when the Streamable HTTP
  ``initialize`` is answered with ``MCP_LEGACY_FALLBACK_STATUSES`` (400, 404,
  405), the same URL is retried with the SDK's ``sse_client`` (a ``GET``
  stream that names the POST endpoint). Fallback rather than up-front
  detection: a modern server costs nothing extra, and a 401/403 is never a
  reason to fall back, so auth errors reach the caller unchanged. When the
  legacy attempt fails too, its own error is raised if it got past the
  legacy ``initialize`` (a legacy server, possibly failing after the call
  left); otherwise the ORIGINAL Streamable HTTP error is (a wrong URL still
  reads "HTTP 404").
- **Every HTTP response passes through ``_GuardedTransport``**, wrapped
  around the real ``httpx`` transport. It is where an HTTP error becomes a
  ``McpTransportError`` carrying the status and the ``WWW-Authenticate``
  header (the SDK itself raises a bare ``HTTPStatusError`` from inside a task
  group, and swallows some errors on an SSE stream), where the size bound is
  enforced, and where a non-JSON, non-SSE answer is caught. The first error
  ends the operation at once.
- **Server-initiated messages are not offered**: CollHive advertises no client
  capabilities, answers a server ``ping`` and refuses any other server
  request with "method not found", and drops notifications.
- **Redirects stay on the endpoint's origin**: the SDK (1.30+) follows a
  redirect only within the configured origin and keeping the method (a
  307/308 trailing-slash normalisation); any other is an ``http`` error, so
  the call's credential is never sent elsewhere.
- **Bounded**: every HTTP read by ``timeouts.http_s``, the whole operation by
  ``timeouts.total_s``, every response by ``MCP_MAX_RESPONSE_BYTES``.
- **Never the upstream body** in an error or a log line: a message names the
  status, the content type, the JSON-RPC field that failed validation, or a
  JSON-RPC ``error.message`` capped at ``MCP_ERROR_DETAIL_MAX_CHARS`` (what
  ``backend.mcp_client.client`` surfaced before this module too — the insufficient-scope
  detection in ``backend.oauth.runtime`` reads it). The SDK's own loggers,
  which quote payloads, are held at ``MCP_SDK_LOG_LEVEL``.

Enforced: ``.importlinter`` (only this module may import ``mcp``) and
``backend/tests/unit/test_mcp_transport_boundary.py`` (no other module opens
an SDK session or builds a JSON-RPC MCP request). The one documented
exception is ``backend.oauth.discovery``'s unauthenticated ``initialize``
probe, which stays plain ``httpx``: it reads only a 401 and its
``WWW-Authenticate`` header, exactly what an SDK session would hide.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal

import anyio
import httpx
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp import types
from mcp.client.session import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from mcp.shared.message import SessionMessage
from pydantic import RootModel, ValidationError

from backend.constants import (
    MCP_CLIENT_NAME,
    MCP_CLIENT_VERSION,
    MCP_ERROR_BODY_PEEK_BYTES,
    MCP_ERROR_DETAIL_MAX_CHARS,
    MCP_LEGACY_FALLBACK_STATUSES,
    MCP_MAX_RESPONSE_BYTES,
    MCP_SDK_LOG_LEVEL,
)

logger = logging.getLogger(__name__)
logging.getLogger("mcp").setLevel(MCP_SDK_LOG_LEVEL)

ErrorKind = Literal["http", "rpc", "protocol", "transport", "timeout"]

_JSON = "application/json"
_SSE = "text/event-stream"
_METHOD_NOT_FOUND = -32601


@dataclass(frozen=True)
class McpTimeouts:
    """*http_s* bounds each HTTP connect/read/write; *total_s* the whole
    operation (initialize included)."""

    http_s: float
    total_s: float


class McpTransportError(Exception):
    """The one error this module raises. ``str()`` is sanitised — never the
    upstream body.

    ``kind``:
      - ``http`` — the server answered a 4xx/5xx, or a redirect the SDK
        would not follow (``status_code``;
        ``www_authenticate`` when it sent that header; ``detail`` is the
        body's JSON-RPC ``error.message``, capped, else its content type);
      - ``rpc`` — a JSON-RPC error response (``rpc_code``; ``detail`` is its
        ``message``, capped);
      - ``protocol`` — an answer that is not valid MCP (not JSON-RPC, not
        JSON/SSE, too large, an unsupported protocol version);
      - ``transport`` — the server could not be reached or the connection
        failed (``transport_error`` is the ``httpx`` exception, when there is
        one);
      - ``timeout`` — the operation outlived ``McpTimeouts.total_s``.
    """

    def __init__(
        self,
        kind: ErrorKind,
        detail: str,
        *,
        status_code: int | None = None,
        www_authenticate: str | None = None,
        rpc_code: int | None = None,
        transport_error: httpx.TransportError | None = None,
        during_initialize: bool = False,
    ) -> None:
        super().__init__(f"HTTP {status_code}: {detail}" if kind == "http" else detail)
        self.kind: ErrorKind = kind
        self.detail = detail
        self.status_code = status_code
        self.www_authenticate = www_authenticate
        self.rpc_code = rpc_code
        self.transport_error = transport_error
        self.during_initialize = during_initialize
        # Whether the operation's own request (the tools/call or tools/list,
        # not the handshake) may have reached the server — set by
        # ``_attempt``. ``backend.mcp_client.client`` never re-sends a tools/call
        # once this is true: the tool may already have run.
        self.request_sent = False
        # Whether the operation got past ``initialize`` (the server speaks
        # this transport) — set by ``_attempt``. Implies nothing was sent
        # when false: the operation's own request goes out after it.
        self.initialized = False

    @property
    def response_headers(self) -> dict[str, str]:
        """The upstream headers a caller may act on (lowercase keys)."""
        return {"www-authenticate": self.www_authenticate} if self.www_authenticate else {}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def list_tools(
    url: str,
    headers: dict[str, str],
    *,
    timeouts: McpTimeouts,
    cursor: str | None = None,
) -> dict[str, Any]:
    """One ``tools/list`` page: the raw JSON-RPC ``result`` dict, unvalidated
    beyond being an object (``backend.mcp_client.manifest`` validates it)."""
    request = types.ClientRequest(
        types.ListToolsRequest(params=types.PaginatedRequestParams(cursor=cursor))
    )
    return await _run(url, headers, timeouts, request)


async def call_tool(
    url: str,
    headers: dict[str, str],
    name: str,
    arguments: dict[str, Any],
    *,
    timeouts: McpTimeouts,
) -> dict[str, Any]:
    """One ``tools/call``: the raw JSON-RPC ``result`` dict (``isError`` is
    the caller's to read)."""
    request = types.ClientRequest(
        types.CallToolRequest(params=types.CallToolRequestParams(name=name, arguments=arguments))
    )
    return await _run(url, headers, timeouts, request)


# ---------------------------------------------------------------------------
# The HTTP seam
# ---------------------------------------------------------------------------


def _base_transport() -> httpx.AsyncBaseTransport:
    """The real network transport. Tests replace this function (and only
    this one) with a fake MCP server — see
    ``backend/tests/fixtures/fake_mcp_server.py``."""
    return httpx.AsyncHTTPTransport()


class _OpState:
    """One operation's first failure (setting it ends the operation), and
    whether its own request has left."""

    def __init__(self, request_method: str) -> None:
        self.request_method = request_method
        self.request_sent = False
        self.initialized = False
        self.error: McpTransportError | None = None
        self.failed = anyio.Event()
        # Whether the server itself sent a JSON-RPC error — else a
        # CONNECTION_CLOSED error is the SDK's own (the stream closed first).
        self.server_sent_error = False

    def fail(self, error: McpTransportError) -> None:
        if self.error is None:
            self.error = error
            self.failed.set()


def _rpc_method(request: httpx.Request) -> tuple[str | None, bool]:
    """The JSON-RPC method of an outbound request and whether it expects a
    response (has an ``id``) — read from the client's own request body."""
    try:
        body = json.loads(request.content or b"null")
    except (ValueError, httpx.RequestNotRead):
        return None, False
    if not isinstance(body, dict):
        return None, False
    method = body.get("method")
    return (method if isinstance(method, str) else None), ("id" in body and "method" in body)


def _summarise_error_body(content_type: str, body: bytes) -> str:
    """A safe summary of an HTTP error body: its JSON-RPC ``error.message``
    (capped), else the content type. Unchanged from the earlier
    ``backend.mcp_client.client._sanitize_body``."""
    if _JSON in content_type:
        try:
            data = json.loads(body)
            if isinstance(data, dict) and "error" in data:
                err = data["error"]
                text = str(err.get("message", err)) if isinstance(err, dict) else str(err)
                return text[:MCP_ERROR_DETAIL_MAX_CHARS]
        except ValueError:
            pass
    ct_short = content_type.split(";")[0].strip() or "unknown"
    return f"non-JSON response (content-type: {ct_short})"


class _ResponseTooLarge(Exception):
    pass


class _BoundedStream(httpx.AsyncByteStream):
    """A response stream that fails past ``MCP_MAX_RESPONSE_BYTES`` and
    reports read failures of a fatal request to the operation."""

    def __init__(self, inner: httpx.AsyncByteStream, state: _OpState, fatal: bool) -> None:
        self._inner = inner
        self._state = state
        self._fatal = fatal

    async def __aiter__(self) -> AsyncIterator[bytes]:
        seen = 0
        try:
            async for chunk in self._inner:
                seen += len(chunk)
                if seen > MCP_MAX_RESPONSE_BYTES:
                    raise _ResponseTooLarge
                yield chunk
        except _ResponseTooLarge:
            if self._fatal:
                self._state.fail(
                    McpTransportError(
                        "protocol",
                        f"the response exceeded {MCP_MAX_RESPONSE_BYTES} bytes",
                    )
                )
            raise
        except httpx.TransportError as exc:
            if self._fatal:
                self._state.fail(_transport_failure(exc))
            raise

    async def aclose(self) -> None:
        await self._inner.aclose()


class _GuardedTransport(httpx.AsyncBaseTransport):
    """Wraps the real transport for ONE operation (see the module docstring).

    A *fatal* request is one whose failure ends the operation: every POST,
    and in legacy mode the GET that carries the replies. The Streamable HTTP
    client's optional background GET stream and its closing DELETE are not.
    """

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        state: _OpState,
        *,
        fatal_methods: frozenset[str],
        check_reply_type: bool,
    ) -> None:
        self._inner = inner
        self._state = state
        self._fatal_methods = fatal_methods
        self._check_reply_type = check_reply_type

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        fatal = request.method in self._fatal_methods
        method, expects_reply = _rpc_method(request) if request.method == "POST" else (None, False)
        is_operation_request = method is not None and method == self._state.request_method
        if is_operation_request:
            # From here the request may reach the server (and a tools/call
            # may run), whatever happens to the reply.
            self._state.request_sent = True
        try:
            response = await self._inner.handle_async_request(request)
        except httpx.TransportError as exc:
            if is_operation_request and isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
                # No connection was made: not one byte of it left.
                self._state.request_sent = False
            if fatal:
                self._state.fail(_transport_failure(exc))
            raise

        # A redirect is left to the SDK, which follows it only within the
        # endpoint's origin keeping the method (a 307/308 trailing-slash
        # normalisation) and otherwise raises for it — so the call's headers
        # never leave the configured origin.
        if fatal and response.status_code >= 400:
            error = await _http_error(response, during_initialize=method == "initialize")
            self._state.fail(error)
            raise error

        replied = 200 <= response.status_code < 300 and response.status_code != 202
        if fatal and self._check_reply_type and expects_reply and replied:
            content_type = response.headers.get("content-type", "").lower()
            if not (content_type.startswith(_JSON) or content_type.startswith(_SSE)):
                await response.aclose()
                ct_short = content_type.split(";")[0].strip() or "unknown"
                error = McpTransportError(
                    "protocol", f"non-JSON response (content-type: {ct_short})"
                )
                self._state.fail(error)
                raise error

        response.stream = _BoundedStream(response.stream, self._state, fatal)  # type: ignore[arg-type]
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


async def _http_error(response: httpx.Response, *, during_initialize: bool) -> McpTransportError:
    """The ``http`` error for a non-2xx response; reads at most
    ``MCP_ERROR_BODY_PEEK_BYTES`` of its body, for the summary only."""
    body = b""
    try:
        async for chunk in response.stream:  # type: ignore[union-attr]
            body += chunk
            if len(body) >= MCP_ERROR_BODY_PEEK_BYTES:
                break
    except httpx.TransportError:
        pass
    finally:
        await response.aclose()
    status = response.status_code
    summary = _summarise_error_body(response.headers.get("content-type", ""), body)
    return McpTransportError(
        "http",
        summary,
        status_code=status,
        www_authenticate=response.headers.get("www-authenticate"),
        during_initialize=during_initialize,
    )


def _transport_failure(exc: httpx.TransportError) -> McpTransportError:
    return McpTransportError(
        "transport", f"transport failure ({type(exc).__name__})", transport_error=exc
    )


def _new_client(
    headers: dict[str, str], timeouts: McpTimeouts, state: _OpState, *, legacy: bool
) -> httpx.AsyncClient:
    """The ``httpx`` client for ONE operation, carrying that call's headers."""
    return httpx.AsyncClient(
        headers=headers,
        timeout=httpx.Timeout(timeouts.http_s),
        follow_redirects=False,
        transport=_GuardedTransport(
            _base_transport(),
            state,
            fatal_methods=frozenset({"GET", "POST"}) if legacy else frozenset({"POST"}),
            check_reply_type=not legacy,
        ),
    )


# ---------------------------------------------------------------------------
# Running one operation
# ---------------------------------------------------------------------------


class _RawResult(RootModel[dict[str, Any]]):
    """A JSON-RPC ``result`` kept exactly as sent."""


Streams = tuple[
    MemoryObjectReceiveStream[SessionMessage | Exception],
    MemoryObjectSendStream[SessionMessage],
]
OpenStreams = Callable[[_OpState], AbstractAsyncContextManager[Streams]]


async def _run(
    url: str, headers: dict[str, str], timeouts: McpTimeouts, request: types.ClientRequest
) -> dict[str, Any]:
    try:
        return await _attempt(_streamable(url, headers, timeouts), timeouts, request)
    except McpTransportError as exc:
        if not (
            exc.kind == "http"
            and exc.during_initialize
            and exc.status_code in MCP_LEGACY_FALLBACK_STATUSES
        ):
            raise
        streamable_error = exc
    logger.info(
        "MCP server refused Streamable HTTP (HTTP %s); trying the legacy HTTP+SSE transport",
        streamable_error.status_code,
    )
    try:
        return await _attempt(_legacy(url, headers, timeouts), timeouts, request)
    except McpTransportError as legacy_error:
        logger.info("Legacy HTTP+SSE attempt failed too: %s", legacy_error)
        if legacy_error.initialized:
            # The server answered the legacy initialize, so it IS a legacy
            # server and its own failure is the real one — and may have come
            # after the call left (request_sent), which a "HTTP 405" would
            # hide. Otherwise (no legacy server there) the Streamable HTTP
            # error stands, so a wrong URL still reads "HTTP 404".
            raise legacy_error from None
        raise streamable_error from None


def _streamable(url: str, headers: dict[str, str], timeouts: McpTimeouts) -> OpenStreams:
    def open_streams(state: _OpState) -> AbstractAsyncContextManager[Streams]:
        return _streamable_streams(url, _new_client(headers, timeouts, state, legacy=False))

    return open_streams


@asynccontextmanager
async def _streamable_streams(url: str, client: httpx.AsyncClient) -> AsyncIterator[Streams]:
    async with client, streamable_http_client(url, http_client=client) as (read, write, _):
        yield read, write


def _legacy(url: str, headers: dict[str, str], timeouts: McpTimeouts) -> OpenStreams:
    def open_streams(state: _OpState) -> AbstractAsyncContextManager[Streams]:
        def factory(**_ignored: Any) -> httpx.AsyncClient:
            # sse_client passes its own headers/timeout/auth; this
            # operation's client already carries the call's own.
            return _new_client(headers, timeouts, state, legacy=True)

        return sse_client(
            url,
            timeout=timeouts.http_s,
            sse_read_timeout=timeouts.http_s,
            httpx_client_factory=factory,
        )

    return open_streams


async def _attempt(
    open_streams: OpenStreams, timeouts: McpTimeouts, request: types.ClientRequest
) -> dict[str, Any]:
    """Run one operation over one transport; raise only ``McpTransportError``
    (carrying ``request_sent``), or a cancellation."""
    state = _OpState(request.root.method)
    try:
        return await _attempt_in(state, open_streams, timeouts, request)
    except McpTransportError as exc:
        exc.request_sent = state.request_sent
        exc.initialized = state.initialized
        raise


def _cancellation(exc: BaseException) -> BaseException | None:
    """The first cancellation inside *exc* (an exception group or not)."""
    cancelled = anyio.get_cancelled_exc_class()
    return next((leaf for leaf in _leaves(exc) if isinstance(leaf, cancelled)), None)


async def _attempt_in(
    state: _OpState,
    open_streams: OpenStreams,
    timeouts: McpTimeouts,
    request: types.ClientRequest,
) -> dict[str, Any]:
    result: list[dict[str, Any]] = []
    try:
        with anyio.fail_after(timeouts.total_s):
            async with open_streams(state) as (read, write):
                to_session, session_read = anyio.create_memory_object_stream[
                    SessionMessage | Exception
                ](0)
                async with anyio.create_task_group() as tg:
                    tg.start_soon(_pump, read, to_session, write, state)
                    tg.start_soon(_cancel_on_failure, state, tg.cancel_scope)
                    async with ClientSession(
                        session_read,
                        write,
                        client_info=types.Implementation(
                            name=MCP_CLIENT_NAME, version=MCP_CLIENT_VERSION
                        ),
                    ) as session:
                        await session.initialize()
                        state.initialized = True
                        response = await session.send_request(request, _RawResult)
                        result.append(response.root)
                    tg.cancel_scope.cancel()
    except TimeoutError:
        if state.error is not None:
            raise state.error from None
        raise McpTransportError(
            "timeout", f"the operation took longer than {timeouts.total_s:g}s"
        ) from None
    except (Exception, BaseExceptionGroup) as exc:  # noqa: BLE001 - mapped below
        # A group holding a cancellation AND an error: the cancellation wins
        # — the caller (a turn being torn down) asked to stop, and mapping
        # the error would swallow that.
        cancellation = _cancellation(exc)
        if cancellation is not None:
            raise cancellation from None
        if state.error is not None:
            raise state.error from None
        mapped = _map_exception(exc, state)
        if mapped is None:
            raise
        raise mapped from None
    if state.error is not None:
        raise state.error
    if not result:  # cancelled without a recorded failure — not expected
        raise McpTransportError("transport", "the operation ended without a response")
    return result[0]


async def _cancel_on_failure(state: _OpState, scope: anyio.CancelScope) -> None:
    await state.failed.wait()
    scope.cancel()


async def _pump(
    read: MemoryObjectReceiveStream[SessionMessage | Exception],
    to_session: MemoryObjectSendStream[SessionMessage | Exception],
    write: MemoryObjectSendStream[SessionMessage],
    state: _OpState,
) -> None:
    """Forward responses to the session; answer or drop everything else.

    A parse failure the SDK reports on the read stream ends the operation at
    once (the SDK alone would leave the request waiting for its timeout).
    """
    async with to_session:
        async for item in read:
            if isinstance(item, Exception):
                state.fail(_protocol_failure(item))
                return
            root = item.message.root
            if isinstance(root, types.JSONRPCResponse | types.JSONRPCError):
                state.server_sent_error |= isinstance(root, types.JSONRPCError)
                await to_session.send(item)
            elif isinstance(root, types.JSONRPCRequest):
                reply: types.JSONRPCResponse | types.JSONRPCError
                if root.method == "ping":
                    reply = types.JSONRPCResponse(jsonrpc="2.0", id=root.id, result={})
                else:
                    reply = types.JSONRPCError(
                        jsonrpc="2.0",
                        id=root.id,
                        error=types.ErrorData(
                            code=_METHOD_NOT_FOUND, message="Method not supported by CollHive"
                        ),
                    )
                await write.send(SessionMessage(types.JSONRPCMessage(reply)))
            # Notifications (progress, logging, list changes) are dropped.


def _describe_invalid_message(exc: ValidationError) -> str:
    """Name what made a message invalid JSON-RPC — field locations and
    pydantic's message only, never an input value."""
    errors = exc.errors()
    if any(err["type"] == "json_invalid" for err in errors):
        return "the response is not valid JSON"
    if all(len(err["loc"]) <= 1 for err in errors):
        return "the response is not a JSON-RPC object"
    inside_error = [err for err in errors if err["loc"][:2] == ("JSONRPCError", "error")]
    if any(len(err["loc"]) > 2 for err in inside_error):
        return "a malformed JSON-RPC error"
    for err in errors:
        if err["loc"][:1] == ("JSONRPCResponse",):
            location = ".".join(str(part) for part in err["loc"][1:])
            return f"{location}: {err['msg']}"
    return "the response is not a valid JSON-RPC message"


def _protocol_failure(exc: Exception) -> McpTransportError:
    if isinstance(exc, ValidationError):
        return McpTransportError("protocol", _describe_invalid_message(exc))
    if isinstance(exc, httpx.TransportError):
        return _transport_failure(exc)
    return McpTransportError("protocol", f"the response could not be read ({type(exc).__name__})")


def _leaves(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        return [leaf for inner in exc.exceptions for leaf in _leaves(inner)]
    return [exc]


def _map_exception(exc: BaseException, state: _OpState) -> McpTransportError | None:
    """Unwrap anyio exception groups and map the most telling failure."""
    leaves = _leaves(exc)
    for leaf in leaves:
        if isinstance(leaf, McpTransportError):
            return leaf
    for leaf in leaves:
        if isinstance(leaf, McpError):
            error = leaf.error
            if error.code == types.CONNECTION_CLOSED and not state.server_sent_error:
                return McpTransportError("transport", "the connection closed before a response")
            return McpTransportError(
                "rpc",
                str(error.message)[:MCP_ERROR_DETAIL_MAX_CHARS],
                rpc_code=error.code,
            )
    for leaf in leaves:
        if isinstance(leaf, httpx.HTTPStatusError):
            return McpTransportError(
                "http",
                "no detail",
                status_code=leaf.response.status_code,
                www_authenticate=leaf.response.headers.get("www-authenticate"),
            )
        if isinstance(leaf, httpx.TransportError):
            return _transport_failure(leaf)
    for leaf in leaves:
        if isinstance(leaf, RuntimeError) and "protocol version" in str(leaf):
            return McpTransportError("protocol", "the server negotiated an unsupported version")
    for leaf in leaves:
        if isinstance(leaf, Exception):
            return McpTransportError("protocol", f"the MCP exchange failed ({type(leaf).__name__})")
    return None  # only cancellations: let them propagate
