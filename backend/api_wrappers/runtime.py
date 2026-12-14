"""Top-level dispatcher for API wrapper tool calls."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from backend.api_wrappers.cli_transport import WrapperDispatchError as CliDispatchError
from backend.api_wrappers.cli_transport import dispatch_cli
from backend.api_wrappers.http_transport import WrapperDispatchError as HttpDispatchError
from backend.api_wrappers.http_transport import dispatch_http
from backend.api_wrappers.operations import CliOperation, HttpOperation
from backend.identity.tokens import (
    _handle_invalid_grant,
    _handle_transient,
    get_or_refresh_token,
)
from backend.oauth.consent import OAuthConsentRequired
from backend.services import _api_wrappers_runtime
from backend.services._session import release_transaction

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
            response=response,
            latency_ms=int((time.monotonic() - start) * 1000),
            error_message=None,
        )
    except (HttpDispatchError, CliDispatchError, WrapperDispatchError) as exc:
        return DispatchResult(
            success=False,
            response=None,
            latency_ms=int((time.monotonic() - start) * 1000),
            error_message=str(exc)[:1024],
        )


async def dispatch_wrapper_tool(
    db: AsyncSession,
    user_id: UUID,
    mcp_server: McpServer,
    tool_name: str,
    arguments: dict[str, Any],
) -> Any:
    """Dispatch a tool call through a wrapper-backed MCP server.

    Raises OAuthConsentRequired if no valid token exists.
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

    # No connection held while the API answers.
    await release_transaction(db)
    result_dispatch = await dispatch_operation(wrapper, op_dict, arguments, access_token)
    if not result_dispatch.success:
        raise WrapperDispatchError(result_dispatch.error_message or "Dispatch failed")
    return result_dispatch.response
