"""Query/crypto helpers for OAuth token storage + the advisory-lock refresh
path.

Private to ``backend/identity/tokens.py`` — the module the tool-dispatch
chokepoint (via ``backend/oauth/runtime.py``) calls to get a per-user OAuth
token, and which the automation/API-wrapper dispatch paths call directly.
Every function here takes the CALLER's already-open ``db`` session and never
opens one of its own.

**Why that matters here specifically — the advisory lock.**
``identity/tokens.py``'s ``_refresh_with_lock`` takes a **transaction-scoped**
PostgreSQL advisory lock (``pg_advisory_xact_lock`` — auto-released on commit
*or* rollback, deliberately) and then, in that SAME transaction, re-checks the
token, reads the encrypted refresh_token, calls the IdP, and writes the new
token. The lock only protects concurrent refreshes if the lock-take and every
guarded read/write run on the SAME session/connection. Moving this SQL text
into this module does not change which connection/transaction it runs on —
that is decided entirely by which ``db`` object ``identity/tokens.py`` passes
in, never by which file defines the function. ``_refresh_with_lock`` itself
stays in ``identity/tokens.py`` and remains the sole owner of the lock/
read/write sequence; this module supplies it with query primitives only.

**pgcrypto raw SQL — moved VERBATIM.** ``select_decrypted_token``,
``select_refresh_row``, and ``update_refreshed_token`` carry the exact SQL
text and bound-parameter shape that used to live inline in
``identity/tokens.py``'s ``get_user_token``/``_refresh_with_lock`` — no
ORM-ification. See ``backend/services/credential_crypto.py``'s module
docstring, which names these two sites (plus one in ``oauth/consent.py``) as
the three pgcrypto call sites that could not be expressed through
``decrypt_column``/``decrypt_value`` and that the dual-key read must
handle explicitly.

Do NOT add a function here that opens its own session — that would be a
DIFFERENT connection from the one holding the advisory lock.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import Text, bindparam, delete, text
from sqlalchemy.dialects.postgresql import ARRAY

from backend.db.constants import OauthEventType
from backend.db.models.credentials import OauthToken
from backend.db.models.governance import AuditOauthEvent

if TYPE_CHECKING:
    from datetime import datetime

    from sqlalchemy.engine import Row
    from sqlalchemy.ext.asyncio import AsyncSession


async def insert_audit_oauth_event(
    db: AsyncSession,
    user_id: UUID,
    mcp_server_id: UUID,
    mcp_server_name: str,
    event_type: OauthEventType,
    payload: dict[str, Any] | None,
) -> None:
    """Wraps the original ``write_audit_oauth_event``'s add+commit."""
    db.add(
        AuditOauthEvent(
            user_id=user_id,
            mcp_server_id=mcp_server_id,
            mcp_server_name=mcp_server_name,
            event_type=event_type,
            payload=payload,
        )
    )
    await db.commit()


async def take_advisory_xact_lock(db: AsyncSession, key: int) -> None:
    """VERBATIM from ``_refresh_with_lock``'s lock acquisition."""
    await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})


async def select_decrypted_token(
    db: AsyncSession, dek: str, user_id: UUID, mcp_server_id: UUID
) -> Row | None:
    """VERBATIM from the original ``get_user_token``'s query."""
    result = await db.execute(
        text(
            "SELECT pgp_sym_decrypt(access_token, :dek), expires_at"
            " FROM oauth_tokens"
            " WHERE user_id = :uid AND mcp_server_id = :sid"
        ),
        {"dek": dek, "uid": str(user_id), "sid": str(mcp_server_id)},
    )
    return result.one_or_none()


async def select_refresh_row(
    db: AsyncSession, dek: str, user_id: UUID, mcp_server_id: UUID
) -> Row | None:
    """The original ``_refresh_with_lock``'s refresh-row query, plus the
    server's ``oauth_token_endpoint_auth_method``."""
    result = await db.execute(
        text(
            "SELECT pgp_sym_decrypt(refresh_token, :dek) AS refresh_token,"
            "       ot.scopes,"
            "       ms.oauth_token_url,"
            "       ms.oauth_client_id,"
            "       ms.oauth_token_endpoint_auth_method,"
            "       ms.oauth_resource,"
            "       pgp_sym_decrypt(ms.oauth_client_secret, :dek) AS client_secret"
            " FROM oauth_tokens ot"
            " JOIN mcp_servers ms ON ms.id = ot.mcp_server_id"
            " WHERE ot.user_id = :uid AND ot.mcp_server_id = :sid"
        ),
        {"dek": dek, "uid": str(user_id), "sid": str(mcp_server_id)},
    )
    return result.one_or_none()


async def update_refreshed_token(
    db: AsyncSession,
    *,
    access_token: str,
    refresh_token: str | None,
    dek: str,
    expires_at: datetime | None,
    scopes: list[str],
    now: datetime,
    user_id: UUID,
    mcp_server_id: UUID,
) -> None:
    """VERBATIM from the original ``_refresh_with_lock``'s UPDATE."""
    await db.execute(
        text(
            "UPDATE oauth_tokens SET"
            "  access_token = pgp_sym_encrypt(:access_token, :dek),"
            "  refresh_token = CASE WHEN CAST(:refresh_token AS text) IS NULL"
            "                       THEN refresh_token"
            "                       ELSE pgp_sym_encrypt("
            "                         CAST(:refresh_token AS text), :dek) END,"
            "  expires_at = :expires_at,"
            "  scopes = :scopes,"
            "  last_refreshed_at = :now"
            " WHERE user_id = :uid AND mcp_server_id = :sid"
        ).bindparams(bindparam("scopes", type_=ARRAY(Text))),
        {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "dek": dek,
            "expires_at": expires_at,
            "scopes": scopes,
            "now": now,
            "uid": str(user_id),
            "sid": str(mcp_server_id),
        },
    )


async def token_row_exists(db: AsyncSession, user_id: UUID, mcp_server_id: UUID) -> bool:
    """VERBATIM from the original ``get_or_refresh_token``'s existence check."""
    row = (
        await db.execute(
            text(
                "SELECT 1 FROM oauth_tokens WHERE user_id = :uid AND mcp_server_id = :sid LIMIT 1"
            ),
            {"uid": str(user_id), "sid": str(mcp_server_id)},
        )
    ).first()
    return row is not None


async def delete_token_row(db: AsyncSession, user_id: UUID, mcp_server_id: UUID) -> None:
    """Wraps the original ``_handle_invalid_grant``'s delete."""
    await db.execute(
        delete(OauthToken).where(
            OauthToken.user_id == user_id,
            OauthToken.mcp_server_id == mcp_server_id,
        )
    )


async def expire_refreshable_token(db: AsyncSession, user_id: UUID, mcp_server_id: UUID) -> bool:
    """Make the stored token read as expired so the next ``get_or_refresh_token``
    refreshes it - only when a refresh token is held. True when one was."""
    result = await db.execute(
        text(
            "UPDATE oauth_tokens SET expires_at = now() - interval '1 second' "
            "WHERE user_id = :uid AND mcp_server_id = :sid AND refresh_token IS NOT NULL "
            "RETURNING 1"
        ),
        {"uid": str(user_id), "sid": str(mcp_server_id)},
    )
    found = result.first() is not None
    await db.commit()
    return found


async def consent_recorded_since(
    db: AsyncSession, user_id: UUID, mcp_server_id: UUID, seconds: float
) -> bool:
    """Whether a consent audit event for this user and server was written in the
    last *seconds* (a consent, renewals included, that was just made)."""
    row = (
        await db.execute(
            text(
                "SELECT 1 FROM audit_oauth_events WHERE user_id = :uid AND mcp_server_id = :sid "
                "AND event_type IN ('consent_initial', 'consent_renewal', "
                "'consent_scope_expansion') "
                "AND timestamp > now() - make_interval(secs => :secs) LIMIT 1"
            ),
            {"uid": str(user_id), "sid": str(mcp_server_id), "secs": seconds},
        )
    ).first()
    return row is not None
