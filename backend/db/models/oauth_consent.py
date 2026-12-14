import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from backend.db.base import Base


class OauthConsentPending(Base):
    """Short-lived OAuth consent state — UNLOGGED, cleaned up by the hourly reaper.

    Each row represents an in-flight Authorization Code flow initiated for
    one user / MCP server pair. The state UUID is the CSRF token.

    Migration 0127: the callback no longer stores the token.
    It keeps the exchange result UNCLAIMED here — ``result_ciphertext``
    (pgcrypto, the same key as ``oauth_tokens``), ``claim_handle_sha256``
    (the one-time claim handle's hash; the handle itself is never stored)
    and ``completed_at`` — until the app that started the consent claims it
    as ``user_id``. The three are set together or not at all
    (``ck_oauth_consent_pending_result_complete``). The row dies on a claim
    or at ``expires_at`` (the reaper), so an unclaimed result never outlives
    the consent window.
    """

    __tablename__ = "oauth_consent_pending"
    __table_args__ = (
        sa.CheckConstraint(
            "(completed_at IS NULL AND result_ciphertext IS NULL"
            " AND claim_handle_sha256 IS NULL)"
            " OR (completed_at IS NOT NULL AND result_ciphertext IS NOT NULL"
            " AND claim_handle_sha256 IS NOT NULL)",
            name="ck_oauth_consent_pending_result_complete",
        ),
        sa.UniqueConstraint(
            "claim_handle_sha256", name="uq_oauth_consent_pending_claim_handle_sha256"
        ),
    )

    state = sa.Column(UUID(as_uuid=True), primary_key=True)
    user_id = sa.Column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)
    mcp_server_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
        nullable=False,
    )
    original_request_context = sa.Column(JSONB, nullable=False)
    expires_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False)
    # RFC 7636 code_verifier (migration 0126) — set by
    # begin_consent when the server does PKCE S256, sent once at the code
    # exchange (cleared then); dies with this single-use row.
    pkce_code_verifier = sa.Column(sa.Text, nullable=True)
    # The unclaimed exchange result (see the class docstring).
    result_ciphertext = sa.Column(sa.LargeBinary, nullable=True)  # pgcrypto BYTEA
    claim_handle_sha256 = sa.Column(sa.Text, nullable=True)
    completed_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
