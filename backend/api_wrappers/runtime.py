"""Top-level dispatcher for API wrapper tool calls."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from backend.api_wrappers.cli_transport import WrapperDispatchError as CliDispatchError
from backend.api_wrappers.cli_transport import dispatch_cli
from backend.api_wrappers.credential_place import credential_place_problem
from backend.api_wrappers.http_transport import WrapperDispatchError as HttpDispatchError
from backend.api_wrappers.http_transport import dispatch_http
from backend.api_wrappers.operations import CliOperation, HttpOperation
from backend.db.constants import McpAuthType
from backend.identity.tokens import (
    _handle_invalid_grant,
    _handle_transient,
    get_or_refresh_token,
)
from backend.oauth.consent import OAuthConsentRequired
from backend.services import _api_wrappers_runtime
from backend.services._session import release_transaction
from backend.services.mcp_credentials import resolve_wrapper_key

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.api_wrappers import ApiWrapper
    from backend.db.models.configuration import McpServer

logger = logging.getLogger(__name__)


class WrapperDispatchError(Exception):
    """Raised when a wrapper tool call fails (non-auth related)."""


@dataclass
class DispatchResult:
    success: bool
    response: Any
    latency_ms: int
    error_message: str | None


REDACTED = "[redacted]"
#: A shorter credential is not scrubbed: replacing a 2-character string would mangle the text.
MIN_SCRUBBED_SECRET_LENGTH = 6


def scrub_secret(value: Any, secret: str | None) -> Any:
    """*value* with every occurrence of *secret* replaced, at any depth.

    An upstream API (or a command) can echo the key it was given in an error body or a
    response; that text goes on to the trace, the model and the test-result rows, so it is
    scrubbed before it leaves the dispatch.
    """
    if not secret or len(secret) < MIN_SCRUBBED_SECRET_LENGTH:
        return value
    if isinstance(value, str):
        return value.replace(secret, REDACTED)
    if isinstance(value, dict):
        return {
            (scrub_secret(k, secret) if isinstance(k, str) else k): scrub_secret(v, secret)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub_secret(v, secret) for v in value]
    return value


def key_place_refusal(wrapper: ApiWrapper, server: McpServer) -> str | None:
    """Why a key-authenticated wrapper cannot send its key, or ``None``.

    A wrapper saved before key authentication was supported may have a template with no
    place for the key; the call is refused instead of going out without it.
    """
    if server.auth_type != McpAuthType.STATIC_API_KEY:
        return None
    problem = credential_place_problem(wrapper.transport, wrapper.token_injection)
    if problem is None:
        return None
    return f"{server.display_name!r} uses an API key but cannot send it. {problem}"


async def dispatch_operation(
    wrapper: ApiWrapper,
    op_dict: dict[str, Any],
    arguments: dict[str, Any],
    access_token: str | None,
) -> DispatchResult:
    """Single transport entry point — used by the runtime and the test runner.

    Never raises; errors are captured in DispatchResult.error_message.
    """
    start = time.monotonic()
    try:
        if wrapper.transport == "http":
            op = HttpOperation(**op_dict)
            response = await dispatch_http(wrapper, op, arguments, access_token)
        elif wrapper.transport == "cli_subprocess":
            op = CliOperation(**op_dict)
            response = await dispatch_cli(wrapper, op, arguments, access_token)
        else:
            raise WrapperDispatchError(f"Unknown transport: {wrapper.transport!r}")
        return DispatchResult(
            success=True,
            response=scrub_secret(response, access_token),
            latency_ms=int((time.monotonic() - start) * 1000),
            error_message=None,
        )
    except (HttpDispatchError, CliDispatchError, WrapperDispatchError) as exc:
        return DispatchResult(
            success=False,
            response=None,
            latency_ms=int((time.monotonic() - start) * 1000),
            error_message=str(scrub_secret(str(exc), access_token))[:1024],
        )


async def dispatch_wrapper_tool(
    db: AsyncSession,
    user_id: UUID,
    mcp_server: McpServer,
    tool_name: str,
    arguments: dict[str, Any],
) -> Any:
    """Dispatch a tool call through a wrapper-backed MCP server.

    Raises OAuthConsentRequired if no valid token exists, and
    ``CredentialRequired`` when a per-employee API key is not stored yet (the call
    does not go out).
    Raises OAuthTransientError on transient IdP failures.
    Raises WrapperDispatchError on dispatch failures.
    """
    wrapper = await _api_wrappers_runtime.get_wrapper_for_mcp_server(db, mcp_server.id)
    if wrapper is None:
        raise WrapperDispatchError(f"No api_wrappers row found for mcp_server {mcp_server.id}")

    op_dict = next((o for o in (wrapper.operations or []) if o.get("name") == tool_name), None)
    if op_dict is None:
        raise WrapperDispatchError(f"Operation {tool_name!r} not found on wrapper")

    access_token: str | None = None
    if mcp_server.auth_type == "oauth":
        token, status = await get_or_refresh_token(db, user_id, mcp_server.id)
        if token is None:
            if status == "no_token":
                raise OAuthConsentRequired(mcp_server.id, mcp_server.display_name, reason="initial")
            if status == "invalid_grant":
                await _handle_invalid_grant(db, user_id, mcp_server)
            if status == "transient":
                await _handle_transient(db, user_id, mcp_server)
        access_token = token
    elif mcp_server.auth_type == McpAuthType.STATIC_API_KEY:
        # A key wrapper never dispatches without its key: it sends the key, asks the
        # employee for their own (CredentialRequired), or is refused.
        refusal = key_place_refusal(wrapper, mcp_server)
        if refusal is not None:
            raise WrapperDispatchError(refusal)
        access_token = await resolve_wrapper_key(db, user_id, mcp_server)
        if access_token is None:
            raise WrapperDispatchError(
                f"{mcp_server.display_name!r} needs its API key: an admin has not set one yet."
            )

    # No connection held while the API answers.
    await release_transaction(db)
    result_dispatch = await dispatch_operation(wrapper, op_dict, arguments, access_token)
    if not result_dispatch.success:
        raise WrapperDispatchError(result_dispatch.error_message or "Dispatch failed")
    return result_dispatch.response
