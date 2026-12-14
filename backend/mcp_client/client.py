"""Outbound MCP tool-call wrapper.

The wire protocol — one MCP session per call over Streamable HTTP (or the
legacy HTTP+SSE transport), ``initialize`` included — is
``backend.mcp_client.transport``'s. This module owns the policy around
it: the circuit breaker, retries, error sanitising and ``isError`` handling.
Retry/circuit-breaker state is in-process and per-server-name.
"""

import asyncio
import base64
import logging
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from backend.constants import MCP_TOOL_CALL_TOTAL_TIMEOUT_S
from backend.mcp_client import transport
from backend.mcp_client.transport import McpTimeouts, McpTransportError

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 30.0
_RETRY_DELAYS = (0.5, 2.0)  # seconds before attempt 2 and attempt 3
_CB_FAILURE_THRESHOLD = 5
_CB_FAILURE_WINDOW_S = 60.0
_CB_OPEN_DURATION_S = 30.0


class McpCallError(Exception):
    """Application-level error from an MCP server (4xx/5xx or JSON-RPC error)."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        response_headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.response_headers: dict[str, str] = response_headers or {}


class CircuitOpenError(McpCallError):
    """Request rejected because the server's circuit breaker is open."""


def build_static_auth_header(scheme: str, header_name: str, credential: str) -> dict[str, str]:
    """Turn a static MCP credential into the one HTTP header pair to send with it.

    the single place a ``(credential_scheme, credential_header,
    credential)`` triple (``mcp_servers.credential_scheme``/
    ``credential_header`` — see ``backend.db.constants.McpCredentialScheme``)
    becomes an outbound header. Every caller that dispatches a request to a
    ``static_api_key`` MCP server — manifest refresh, tool listing, a chat
    or automation tool call, the admin's Test connection — builds its
    headers through this function and no other, so there is exactly one
    place scheme handling can go wrong.

    ``scheme``:
      - ``"bearer"`` (the default): ``{"Authorization": "Bearer <credential>"}``.
      - ``"basic"``: the stored *credential* is ``"user:password"`` —
        this function base64-encodes it, so neither the admin (typing the
        server's shared key) nor an employee (typing their own per-user
        credential) ever pastes base64 by hand:
        ``{"Authorization": "Basic <base64(credential)>"}``.
      - ``"header"``: the credential goes verbatim under *header_name*:
        ``{header_name: credential}``.

    Raises ``ValueError`` for any other *scheme* — every caller passes a
    ``McpCredentialScheme`` value read off a CHECK-constrained DB column, so
    this can only fire on a genuine programming error, never live user input.
    """
    if scheme == "bearer":
        return {"Authorization": f"Bearer {credential}"}
    if scheme == "basic":
        encoded = base64.b64encode(credential.encode()).decode()
        return {"Authorization": f"Basic {encoded}"}
    if scheme == "header":
        return {header_name: credential}
    raise ValueError(f"Unknown credential scheme: {scheme!r}")


@dataclass
class _CBState:
    failures: list[float] = field(default_factory=list)
    open_until: float = 0.0


# Keyed by the server's id: a display name is editable, so a
# rename must not hand a tripped breaker to a new key (or a deleted
# server's to a new server).
_circuit_breakers: dict[UUID, _CBState] = {}


def _cb(server_id: UUID) -> _CBState:
    if server_id not in _circuit_breakers:
        _circuit_breakers[server_id] = _CBState()
    return _circuit_breakers[server_id]


def _record_failure(state: _CBState, now: float) -> None:
    cutoff = now - _CB_FAILURE_WINDOW_S
    state.failures = [t for t in state.failures if t > cutoff]
    state.failures.append(now)
    if len(state.failures) >= _CB_FAILURE_THRESHOLD:
        state.open_until = now + _CB_OPEN_DURATION_S
        state.failures.clear()
        logger.warning("Circuit breaker opened for server (threshold reached)")


def _clear_stale(state: _CBState, now: float) -> None:
    cutoff = now - _CB_FAILURE_WINDOW_S
    state.failures = [t for t in state.failures if t > cutoff]


def _extract_mcp_error_text(result: dict) -> str:
    """Extract a human-readable error string from an MCP tool result with isError=true.

    Joins the ``text`` fields from ``result["content"]`` items; falls back to
    the full ``str(result)`` when no text content is present.
    """
    content = result.get("content")
    if isinstance(content, list):
        parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("text")]
        if parts:
            return " ".join(parts)[:200]
    return str(result)[:200]


async def call_tool(
    base_url: str,
    server_id: UUID,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    server_label: str = "",
    auth_headers: dict[str, str] | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> Any:
    """Call an MCP tool (``tools/call``) and return its ``result``.

    Raises CircuitOpenError when the circuit is tripped.
    Raises McpCallError for an HTTP 4xx (no retry; ``status_code`` and the
    ``WWW-Authenticate`` header in ``response_headers``), a JSON-RPC error,
    an invalid MCP answer or a tool result with ``isError``, or on
    exhausted retries.
    Retries up to 2 times on a transport failure or 5xx that happened BEFORE
    the ``tools/call`` request was sent (a refused connection, a failed
    ``initialize``); after it was sent (a timeout — including outliving
    ``MCP_TOOL_CALL_TOTAL_TIMEOUT_S`` —, a dropped stream, a 5xx on the call
    itself) it raises at once, since the tool may already have run. Every
    one of these counts toward the circuit breaker.

    *server_id* keys the circuit breaker; *server_label* (the current display
    name) is only what error messages call the server by.

    *auth_headers* go on this call only — every attempt opens its own MCP
    session with them (identity proxying; never a shared client).
    """
    server_name = server_label or str(server_id)
    state = _cb(server_id)
    now = time.monotonic()

    if now < state.open_until:
        remaining = state.open_until - now
        raise CircuitOpenError(
            f"Circuit open for {server_name!r} — fast-failing for {remaining:.1f}s more"
        )

    headers = dict(auth_headers or {})
    timeouts = McpTimeouts(http_s=timeout_s, total_s=MCP_TOOL_CALL_TOTAL_TIMEOUT_S)
    last_exc: Exception | None = None

    for attempt in range(len(_RETRY_DELAYS) + 1):
        if attempt > 0:
            await asyncio.sleep(_RETRY_DELAYS[attempt - 1])

        try:
            result = await transport.call_tool(
                base_url, headers, tool_name, arguments, timeouts=timeouts
            )
        except McpTransportError as exc:
            status = exc.status_code
            if exc.kind in ("transport", "timeout") or (status is not None and status >= 500):
                # Transport failure or server error: always counted by the
                # circuit breaker. Retried ONLY when the tools/call itself
                # provably never left (a refused connection, a failed
                # initialize): once it was sent the tool may have run, and a
                # re-send could run a mutating tool (a deploy, a payment)
                # twice. A timeout, a dropped stream or a
                # 5xx on the tools/call itself is raised at once.
                _record_failure(state, time.monotonic())
                if status is not None:
                    failure = McpCallError(
                        f"MCP server {server_name!r} returned {status}", status_code=status
                    )
                else:
                    failure = McpCallError(
                        f"MCP call to {server_name!r}/{tool_name!r} failed: {exc}"
                    )
                if exc.request_sent:
                    logger.debug(
                        "MCP failure after tools/call was sent (attempt %d/%d) — not retried: %s",
                        attempt + 1,
                        len(_RETRY_DELAYS) + 1,
                        exc,
                    )
                    raise failure from None
                last_exc = failure
                logger.debug(
                    "MCP transport failure before tools/call was sent (attempt %d/%d): %s",
                    attempt + 1,
                    len(_RETRY_DELAYS) + 1,
                    exc,
                )
                continue
            if exc.kind == "http":
                # Client error (any non-2xx below 500) — surface immediately, never retry
                raise McpCallError(
                    f"MCP server {server_name!r} returned {status}: {exc.detail}",
                    status_code=status,
                    response_headers=exc.response_headers,
                ) from None
            # The server answered: a JSON-RPC error or an invalid MCP answer.
            _clear_stale(state, time.monotonic())
            if exc.kind == "rpc":
                raise McpCallError(
                    f"MCP JSON-RPC error from {server_name!r}/{tool_name!r}: {exc.detail}"
                ) from None
            raise McpCallError(
                f"MCP server {server_name!r} returned an invalid answer for {tool_name!r}: {exc}"
            ) from None

        # Success
        _clear_stale(state, time.monotonic())
        if result.get("isError"):
            text = _extract_mcp_error_text(result)
            raise McpCallError(f"MCP tool error from {server_name!r}/{tool_name!r}: {text}")
        return result

    raise McpCallError(
        f"MCP call to {server_name!r}/{tool_name!r} failed after {len(_RETRY_DELAYS) + 1} attempts"
    ) from last_exc
