"""OAuth-aware MCP tool call wrapper.

Handles token retrieval, 401 detect-and-refresh, 403 insufficient_scope detection,
and audit event writing.
Raises OAuthConsentRequired or OAuthTransientError instead of returning error codes.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from backend.db.constants import OauthEventType
from backend.identity.tokens import (
    _handle_invalid_grant,
    _handle_transient,
    get_or_refresh_token,
    write_audit_oauth_event,
)
from backend.mcp_client import client as mcp_client
from backend.mcp_client.client import McpCallError
from backend.oauth.consent import OAuthConsentRequired
from backend.services._session import release_transaction
from backend.services.tool_source_names import tool_source_label

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.configuration import McpServer

logger = logging.getLogger(__name__)

_SCOPE_HEADER_RE = re.compile(r'scope="([^"]+)"', re.IGNORECASE)


@dataclass(frozen=True)
class _ServerRef:
    """The server fields the token path's failure handlers read, as plain values."""

    id: UUID
    display_name: str


def _extract_missing_scopes(exc: McpCallError) -> list[str]:
    """Best-effort extraction of scope names from a 403 McpCallError.

    Tries (in order):
      1. WWW-Authenticate: Bearer scope="..." header (RFC 6750 §3.1)
      2. JSON body fields: 'scope' or 'required_scopes'
      3. Falls back to empty list — callers must handle that gracefully.
    """
    scopes: list[str] = []

    auth_header = exc.response_headers.get("www-authenticate", "")
    match = _SCOPE_HEADER_RE.search(auth_header)
    if match:
        scopes.extend(match.group(1).split())

    body = str(exc)
    if not scopes and body:
        try:
            import json

            data = json.loads(body[body.index("{") :])
            if "scope" in data:
                scopes.extend(str(data["scope"]).split())
            if "required_scopes" in data:
                scopes.extend(str(s) for s in data["required_scopes"])
        except Exception:
            pass

    return list(dict.fromkeys(scopes))  # dedupe, preserve order


async def resolve_oauth_token(
    db: AsyncSession,
    user_id: UUID,
    server: McpServer,
    *,
    no_token_reason: str = "initial",
) -> str:
    """Return *user_id*'s usable access token for *server*, refreshing it if expired.

    The one OAuth token path: chat and automation dispatch
    (``call_mcp_tool_with_auth`` below, on both its first attempt and its
    401 retry) and every admin-initiated call to an OAuth server
    (``backend.services.mcp_credentials.resolve_admin_auth_headers`` — the
    manifest refresh, Test connection and the registration fetch, as the
    acting admin) read the token here, so there is no second copy of the
    refresh or failure mapping. Never logs or returns anything but the token.

    Raises ``OAuthConsentRequired`` (reason *no_token_reason*) when no
    ``oauth_tokens`` row exists; on a rejected refresh
    (``invalid_grant``) audits it, deletes the stale row and raises
    ``OAuthConsentRequired("renewal")``; on a transient IdP/network failure
    audits it and raises ``OAuthTransientError``.
    """
    # Read before the token path runs: a rejected or failed refresh rolls the
    # session back, which expires every row it holds — reading ``server.id``
    # afterwards would be a lazy load, which an async session refuses.
    ref = _ServerRef(id=server.id, display_name=server.display_name)
    token, status = await get_or_refresh_token(db, user_id, ref.id)
    if token is not None:
        return token
    if status == "no_token":
        raise OAuthConsentRequired(ref.id, ref.display_name, reason=no_token_reason)
    if status == "invalid_grant":
        await _handle_invalid_grant(db, user_id, ref)
    if status == "transient":
        await _handle_transient(db, user_id, ref)
    # Both handlers always raise, and get_or_refresh_token has no other status.
    raise RuntimeError(f"Unexpected OAuth token status {status!r}")


async def call_mcp_tool_with_auth(
    db: AsyncSession,
    user_id: UUID,
    server: McpServer,
    tool_name: str,
    arguments: dict[str, Any],
) -> Any:
    """Call an OAuth-protected MCP tool, handling token refresh and re-auth.

    Flow:
      1. Get/refresh token.  If missing entirely → OAuthConsentRequired("initial").
         If invalid_grant → audit token_refresh_failed, delete row, OAuthConsentRequired("renewal").
         If transient → audit token_refresh_failed, raise OAuthTransientError.
      2. Call MCP tool.
      3. On 401: attempt one refresh.
         Same outcome mapping as above.
      4. On success: return result.
      5. On non-401 McpCallError: re-raise for caller.
    """
    token = await resolve_oauth_token(db, user_id, server, no_token_reason="initial")
    # No connection held while the upstream answers.
    await release_transaction(db)

    try:
        return await mcp_client.call_tool(
            server.base_url,
            server.id,
            tool_name,
            arguments,
            auth_headers={"Authorization": f"Bearer {token}"},
            server_label=server.display_name,
        )
    except McpCallError as exc:
        sc = getattr(exc, "status_code", None)
        if sc == 403 and "insufficient_scope" in str(exc).lower():
            await _handle_insufficient_scope(db, user_id, server, tool_name, exc)
        if sc != 401:
            raise

    # Got a 401 — attempt exactly one refresh.
    logger.info(
        "MCP 401 for server %s — attempting token refresh",
        tool_source_label(server.id, server.display_name),
    )
    token = await resolve_oauth_token(db, user_id, server, no_token_reason="renewal")
    await release_transaction(db)

    try:
        return await mcp_client.call_tool(
            server.base_url,
            server.id,
            tool_name,
            arguments,
            auth_headers={"Authorization": f"Bearer {token}"},
            server_label=server.display_name,
        )
    except McpCallError as exc:
        if exc.status_code == 403 and "insufficient_scope" in str(exc).lower():
            await _handle_insufficient_scope(db, user_id, server, tool_name, exc)
        raise


async def _handle_insufficient_scope(
    db: AsyncSession,
    user_id: UUID,
    server: McpServer,
    tool_name: str,
    exc: McpCallError,
) -> None:
    """Write audit row and raise OAuthConsentRequired(insufficient_scope)."""
    missing = _extract_missing_scopes(exc)
    await write_audit_oauth_event(
        db,
        user_id,
        server.id,
        server.display_name,
        OauthEventType.OAUTH_MISSING_SCOPE_OBSERVED,
        {
            "missing_scopes": missing,
            "tool_name": tool_name,
            "server_name": server.display_name,
            "currently_configured_scopes": server.oauth_scopes or [],
        },
    )
    raise OAuthConsentRequired(server.id, server.display_name, reason="insufficient_scope")
