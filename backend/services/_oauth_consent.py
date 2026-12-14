"""Query/crypto helpers for the OAuth consent flow.

Private to ``backend/oauth/consent.py``. Every function here takes the
CALLER's already-open ``db`` session and never opens one of its own —
``begin_consent`` and ``complete_consent`` each run as one transaction on the
caller's session (the consent-server lookup and
``begin_consent`` share the chat turn's session/transaction, so a rolled-back
consent leaves no partial rows; ``complete_consent`` commits internally on
every exit path). Mirrors ``backend/services/_rbac_enforce.py``'s /
``backend/services/_identity_tokens.py``'s established shape (private,
db-taking, no session ownership) for this same slice.

**pgcrypto raw SQL — moved VERBATIM.** ``decrypt_client_secret`` carries the
exact SQL text and bound-parameter shape that used to live inline in
``complete_consent``. See ``backend/services/credential_crypto.py``'s module
docstring, which names this as one of the three pgcrypto call sites the
dual-key read must handle explicitly (alongside the two in
``identity/tokens.py``).

Do NOT add a function here that opens its own session.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import Text, bindparam, select, text
from sqlalchemy.dialects.postgresql import ARRAY

from backend.db.constants import OauthEventType
from backend.db.models.configuration import McpServer
from backend.db.models.governance import AuditOauthEvent
from backend.db.models.oauth_consent import OauthConsentPending

if TYPE_CHECKING:
    from datetime import datetime

    from sqlalchemy.ext.asyncio import AsyncSession


async def get_mcp_server(db: AsyncSession, server_id: UUID) -> McpServer | None:
    """Wraps the original ``get_server_for_consent`` / ``complete_consent``'s
    ``db.get(McpServer, ...)`` lookup — used by both."""
    return await db.get(McpServer, server_id)


async def get_consent_pending(db: AsyncSession, state: UUID) -> OauthConsentPending | None:
    """Wraps the original ``complete_consent``'s ``db.get(OauthConsentPending, ...)``."""
    return await db.get(OauthConsentPending, state)


def add_consent_pending(
    db: AsyncSession,
    *,
    state: UUID,
    user_id: UUID,
    mcp_server_id: UUID,
    original_request_context: dict,
    expires_at: datetime,
    pkce_code_verifier: str | None,
) -> None:
    """Wraps the original ``begin_consent``'s ``db.add(OauthConsentPending(...))``.

    Does not commit — the caller commits, exactly as before.
    ``pkce_code_verifier`` is None for a server without PKCE.
    """
    db.add(
        OauthConsentPending(
            state=state,
            user_id=user_id,
            mcp_server_id=mcp_server_id,
            original_request_context=original_request_context,
            expires_at=expires_at,
            pkce_code_verifier=pkce_code_verifier,
        )
    )


async def store_unclaimed_result(
    db: AsyncSession,
    *,
    state: UUID,
    result_json: str,
    dek: str,
    claim_handle_sha256: str,
) -> bool:
    """Keep the exchange result UNCLAIMED on the pending row.

    One conditional UPDATE: encrypts *result_json* in-DB (``pgp_sym_encrypt``
    under the credential key — never plaintext at rest), records the claim
    handle's hash and ``completed_at``, and clears the PKCE verifier (spent
    by the exchange). ``completed_at IS NULL`` makes a second, concurrent
    callback for the same ``state`` a no-op; returns False when no row was
    updated. Does not commit.
    """
    result = await db.execute(
        text(
            "UPDATE oauth_consent_pending SET"
            " result_ciphertext = pgp_sym_encrypt(:result_json, :dek),"
            " claim_handle_sha256 = :handle_sha256,"
            " completed_at = now(),"
            " pkce_code_verifier = NULL"
            " WHERE state = :state AND completed_at IS NULL"
            " RETURNING state"
        ),
        {
            "result_json": result_json,
            "dek": dek,
            "handle_sha256": claim_handle_sha256,
            "state": str(state),
        },
    )
    return result.scalar_one_or_none() is not None


async def lock_pending_by_claim_handle(
    db: AsyncSession, claim_handle_sha256: str
) -> OauthConsentPending | None:
    """The completed pending row a claim handle names, locked
    ``FOR UPDATE`` so two concurrent claims of one handle cannot both read it
    (the second waits, then finds the row gone). None when no row has it."""
    result = await db.execute(
        select(OauthConsentPending)
        .where(OauthConsentPending.claim_handle_sha256 == claim_handle_sha256)
        .with_for_update()
    )
    return result.scalar_one_or_none()


async def decrypt_unclaimed_result(db: AsyncSession, dek: str, state: UUID) -> str | None:
    """The pending row's decrypted exchange result (JSON text)."""
    result = await db.execute(
        text(
            "SELECT pgp_sym_decrypt(result_ciphertext, :dek)"
            " FROM oauth_consent_pending WHERE state = :state"
        ),
        {"dek": dek, "state": str(state)},
    )
    return result.scalar_one_or_none()


async def decrypt_client_secret(db: AsyncSession, dek: str, server_id: UUID) -> str | None:
    """VERBATIM from the original ``complete_consent``'s client-secret decrypt."""
    result = await db.execute(
        text("SELECT pgp_sym_decrypt(oauth_client_secret, :dek) FROM mcp_servers WHERE id = :id"),
        {"dek": dek, "id": str(server_id)},
    )
    return result.scalar_one_or_none()


async def delete_oauth_token_row(db: AsyncSession, user_id: UUID, mcp_server_id: UUID) -> None:
    """VERBATIM from the original ``complete_consent``'s upsert-delete half."""
    await db.execute(
        text(
            "DELETE FROM oauth_tokens WHERE user_id = :user_id AND mcp_server_id = :mcp_server_id"
        ),
        {"user_id": str(user_id), "mcp_server_id": str(mcp_server_id)},
    )


async def insert_oauth_token_row(
    db: AsyncSession,
    *,
    user_id: UUID,
    mcp_server_id: UUID,
    access_token: str,
    refresh_token: str | None,
    dek: str,
    token_expires_at: datetime | None,
    scopes: list[str],
) -> None:
    """VERBATIM from the original ``complete_consent``'s upsert-insert half."""
    await db.execute(
        text(
            "INSERT INTO oauth_tokens"
            " (user_id, mcp_server_id, access_token, refresh_token, expires_at, scopes)"
            " VALUES ("
            "  :user_id,"
            "  :mcp_server_id,"
            "  pgp_sym_encrypt(:access_token, :dek),"
            "  CASE WHEN CAST(:refresh_token AS text) IS NULL THEN NULL"
            "       ELSE pgp_sym_encrypt(CAST(:refresh_token AS text), :dek) END,"
            "  :token_expires_at,"
            "  :scopes"
            " )"
        ).bindparams(bindparam("scopes", type_=ARRAY(Text))),
        {
            "user_id": str(user_id),
            "mcp_server_id": str(mcp_server_id),
            "access_token": access_token,
            "refresh_token": refresh_token,
            "dek": dek,
            "token_expires_at": token_expires_at,
            "scopes": scopes,
        },
    )


def add_audit_oauth_event(
    db: AsyncSession,
    *,
    user_id: UUID,
    mcp_server_id: UUID,
    mcp_server_name: str,
    event_type: OauthEventType,
    payload: dict | None = None,
) -> None:
    """Wraps the original ``complete_consent``'s ``db.add(AuditOauthEvent(...))``.

    Does not commit — the caller's final ``db.commit()`` (which also consumes
    the pending row) covers this, exactly as before. ``mcp_server_name`` is
    the denormalised name — the caller already holds the
    ``McpServer`` row it came from.
    """
    db.add(
        AuditOauthEvent(
            user_id=user_id,
            mcp_server_id=mcp_server_id,
            mcp_server_name=mcp_server_name,
            event_type=event_type,
            payload=payload,
        )
    )
