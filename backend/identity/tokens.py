"""OAuth token retrieval, refresh, and audit helpers.

Transport-neutral: knows about the DB and pgcrypto but not about HTTP/MCP.

the raw queries this module used to write inline now live in
``backend/services/_identity_tokens.py`` (private, db-taking — see that
module's docstring). This file keeps ALL of the advisory-lock orchestration,
the IdP network call, and the branching/error-mapping logic, and stays
db-taking on purpose: the transaction-scoped advisory lock taken in
``_refresh_with_lock`` and every operation it guards (the re-check, the
refresh-token read, the IdP call, the write) must run in ONE transaction on
ONE session — see the lock-acquisition comment below and
``backend/services/_identity_tokens.py``'s docstring for why.
"""

from __future__ import annotations

import hashlib
import logging
import struct
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

import httpx

from backend.db.constants import OauthEventType
from backend.oauth.consent import OAuthConsentRequired
from backend.oauth.protocol import (
    OAuthTokenResponseError,
    post_token_request,
    split_scope,
    token_client_auth,
)
from backend.services import _identity_tokens
from backend.services.credential_crypto import credential_key

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Refresh a token this many seconds before it actually expires.
_REFRESH_BUFFER_SECONDS = 60

# IdP error codes that mean the refresh token itself is dead — revoked or
# expired — so only a fresh consent helps. ``invalid_grant`` is
# RFC 6749 §5.2's; ``bad_refresh_token`` is GitHub's (answered with HTTP 200).
_DEAD_REFRESH_TOKEN_ERRORS = frozenset({"invalid_grant", "bad_refresh_token"})


def _advisory_lock_key(user_id: UUID, server_id: UUID) -> int:
    """Deterministic 64-bit signed int for pg_advisory_lock from (user_id, server_id)."""
    digest = hashlib.sha256(f"{user_id}:{server_id}".encode()).digest()
    return struct.unpack_from(">q", digest[:8])[0]


async def write_audit_oauth_event(
    db: AsyncSession,
    user_id: UUID,
    mcp_server_id: UUID,
    mcp_server_name: str,
    event_type: OauthEventType,
    payload: dict[str, Any] | None = None,
) -> None:
    """Append an audit_oauth_events row (fire-and-commit). Never raises.

    ``mcp_server_name`` is the denormalised display name
    — callers already hold the ``McpServer`` row (``server.display_name``),
    so it costs no extra query here.
    """
    try:
        await _identity_tokens.insert_audit_oauth_event(
            db, user_id, mcp_server_id, mcp_server_name, event_type, payload
        )
    except Exception:
        logger.exception(
            "Failed to write audit_oauth_events row (type=%s, user=%s, server=%s)",
            event_type,
            user_id,
            mcp_server_id,
        )
        await db.rollback()


async def get_user_token(
    db: AsyncSession,
    user_id: UUID,
    mcp_server_id: UUID,
) -> str | None:
    """Return the plaintext access token, or None if absent / expired past the refresh buffer.

    Does NOT attempt refresh — call _refresh_with_lock first when a token is needed.
    The returned string must never be logged or returned to a client.
    """
    dek = credential_key()
    row = await _identity_tokens.select_decrypted_token(db, dek, user_id, mcp_server_id)
    if row is None:
        return None

    plaintext, expires_at = row
    if expires_at is not None:
        now = datetime.now(UTC)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if now >= expires_at - timedelta(seconds=_REFRESH_BUFFER_SECONDS):
            return None  # needs refresh

    return plaintext


async def _refresh_with_lock(
    db: AsyncSession,
    user_id: UUID,
    mcp_server_id: UUID,
) -> Literal["refreshed", "invalid_grant", "transient"]:
    """Attempt a token refresh under a PostgreSQL advisory lock.

    Returns:
      "refreshed"      — new token written to oauth_tokens
      "invalid_grant"  — IdP rejected refresh_token (``invalid_grant``, or GitHub's
                         ``bad_refresh_token`` on a 200); row should be deleted by caller
      "transient"      — network / IdP 5xx / any other refusal or unreadable reply;
                         caller should surface a transient error
    """
    lock_key = _advisory_lock_key(user_id, mcp_server_id)

    # Transaction-scoped advisory lock: auto-released on commit *or* rollback, so a
    # failed transaction can never leak the lock back to the pool. Everything below,
    # up to the commit/rollback that releases it, MUST run on this same `db` session —
    # see this module's docstring and backend/services/_identity_tokens.py's.
    await _identity_tokens.take_advisory_xact_lock(db, lock_key)
    try:
        # Re-check after acquiring lock — a concurrent refresh may have succeeded.
        token_now = await get_user_token(db, user_id, mcp_server_id)
        if token_now is not None:
            return "refreshed"

        # Load row for refresh_token and server info.
        dek = credential_key()
        row = await _identity_tokens.select_refresh_row(db, dek, user_id, mcp_server_id)
        if row is None or not row.refresh_token:
            await db.rollback()
            return "invalid_grant"

        # The server's token-endpoint auth method — a public
        # client sends no secret, client_secret_basic sends it as a header.
        auth_fields, auth_headers = token_client_auth(
            row.oauth_token_endpoint_auth_method, row.oauth_client_id, row.client_secret
        )

        form = {
            "grant_type": "refresh_token",
            "refresh_token": row.refresh_token,
            **auth_fields,
            # RFC 8707, a discovered server only.
            **({"resource": row.oauth_resource} if row.oauth_resource else {}),
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as http:
                token = await post_token_request(http, row.oauth_token_url, form, auth_headers)
        except OAuthTokenResponseError as exc:
            # Accept JSON, a form-encoded reply read too, an
            # ``error`` field a failure even on HTTP 200 (GitHub). A dead
            # refresh token asks for a fresh consent; anything else —
            # an unreadable reply, a 5xx, a misconfigured client — stays
            # transient, as before. Logged: status and IdP error code only.
            await db.rollback()
            logger.warning(
                "Token refresh failed for server %s: %s, HTTP %s, IdP error %s",
                mcp_server_id,
                exc.kind,
                exc.status_code,
                exc.error,
            )
            if (
                exc.kind == "idp_error"
                and exc.status_code < 500
                and exc.error in _DEAD_REFRESH_TOKEN_ERRORS
            ):
                return "invalid_grant"
            return "transient"
        except Exception:
            logger.exception("Network error during token refresh for server %s", mcp_server_id)
            await db.rollback()
            return "transient"

        # RFC 6749 §6: an omitted refresh_token means keep the current one.
        new_refresh = token.refresh_token or row.refresh_token
        new_expires_at = (
            datetime.now(UTC) + timedelta(seconds=token.expires_in) if token.expires_in else None
        )
        new_scopes = split_scope(token.scope) or row.scopes
        new_access = token.access_token

        now_ts = datetime.now(UTC)
        await _identity_tokens.update_refreshed_token(
            db,
            access_token=new_access,
            refresh_token=new_refresh,
            dek=dek,
            expires_at=new_expires_at,
            scopes=new_scopes,
            now=now_ts,
            user_id=user_id,
            mcp_server_id=mcp_server_id,
        )
        await db.commit()
        # Commit releases the xact lock — no manual unlock needed.
        return "refreshed"

    except Exception:
        # Unexpected exception: roll back so the xact lock is released and the
        # session is left in a clean state before the connection returns to the pool.
        await db.rollback()
        raise


async def get_or_refresh_token(
    db: AsyncSession,
    user_id: UUID,
    mcp_server_id: UUID,
) -> tuple[str | None, Literal["ok", "no_token", "invalid_grant", "transient"]]:
    """Return (plaintext_token, status).

    Statuses:
      "ok"            — token returned
      "no_token"      — no oauth_tokens row exists; caller should trigger initial consent
      "invalid_grant" — row exists but refresh was rejected; caller should trigger renewal
      "transient"     — network / IdP 5xx failure
    """
    token = await get_user_token(db, user_id, mcp_server_id)
    if token is not None:
        return token, "ok"

    exists = await _identity_tokens.token_row_exists(db, user_id, mcp_server_id)
    if not exists:
        return None, "no_token"

    outcome = await _refresh_with_lock(db, user_id, mcp_server_id)
    if outcome == "refreshed":
        token = await get_user_token(db, user_id, mcp_server_id)
        if token is not None:
            return token, "ok"
        return None, "transient"

    return None, outcome


class OAuthTransientError(Exception):
    """Raised when token refresh fails due to a transient IdP / network failure."""


async def _handle_invalid_grant(
    db: AsyncSession,
    user_id: UUID,
    server: Any,
) -> None:
    """Write audit row, delete stale token, raise OAuthConsentRequired(renewal)."""
    await write_audit_oauth_event(
        db,
        user_id,
        server.id,
        server.display_name,
        OauthEventType.TOKEN_REFRESH_FAILED,
        {"reason": "invalid_grant"},
    )
    await _identity_tokens.delete_token_row(db, user_id, server.id)
    await db.commit()
    raise OAuthConsentRequired(server.id, server.display_name, reason="renewal")


async def _handle_transient(
    db: AsyncSession,
    user_id: UUID,
    server: Any,
) -> None:
    """Write audit row and raise OAuthTransientError."""
    await write_audit_oauth_event(
        db,
        user_id,
        server.id,
        server.display_name,
        OauthEventType.TOKEN_REFRESH_FAILED,
        {"reason": "transient"},
    )
    raise OAuthTransientError(
        f"Temporary failure refreshing OAuth token for {server.display_name!r}."
        " Please try again in a moment."
    )
