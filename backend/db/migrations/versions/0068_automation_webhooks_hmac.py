"""Add HMAC auth support to automation_webhooks (HMAC slice).

Changes:
  1. Widen ``ck_automation_webhooks_auth_type`` from ``auth_type = 'token'``
     to ``auth_type IN ('token', 'hmac')``.
  2. Add ``encrypted_secret BYTEA NULL`` — pgcrypto ciphertext
     (``pgp_sym_encrypt``) of the shared HMAC secret. Set only for
     ``auth_type='hmac'``. Unlike ``secret_hash`` (a one-way sha256 digest,
     fine for a bearer-token compare), HMAC verification needs the ORIGINAL
     secret back to recompute ``HMAC-SHA256(secret, raw_body)`` — so it must
     be reversibly encrypted, not hashed. Same DEK/pattern as
     ``llm_provider_credentials.api_key`` / ``mcp_servers.oauth_client_secret``.
  3. Add ``signature_header TEXT NULL`` — a snapshot of the owning block's
     ``config.signature_header`` at mint time (e.g. "X-Hub-Signature-256"),
     so the inbound endpoint is self-contained and doesn't need to re-read
     the block at verify time. Set only for ``auth_type='hmac'``.
  4. ``secret_hash`` becomes NULLable — a token webhook still requires it
     (enforced by the new shape CHECK below); an hmac webhook has none.
  5. New ``ck_automation_webhooks_auth_shape`` CHECK enforces each mode is
     well-formed:
       token -> secret_hash IS NOT NULL AND encrypted_secret IS NULL
       hmac  -> encrypted_secret IS NOT NULL AND signature_header IS NOT NULL
                (secret_hash is irrelevant for hmac and is left NULL by the
                minting code, but the CHECK does not otherwise constrain it —
                only encrypted_secret/signature_header presence matters).

v1 HMAC scope ("HMAC auth" checklist): generic
HMAC-SHA256 over the RAW request body, hex-encoded, tolerating an optional
``sha256=``/``<algo>=`` prefix. Provider-specific timestamped schemes
(Stripe ``t=...,v1=...``, Slack ``v0:ts:body``) are explicitly OUT OF SCOPE
for this migration/slice — ``config.provider`` on the block stays a
cosmetic label, it does not switch signing schemes.

Revision ID: 0068
Revises: 0067
Create Date: 2026-07-28
"""

import sqlalchemy as sa
from alembic import op

revision = "0068"
down_revision = "0067"
branch_labels = None
depends_on = None

_TABLE = "automation_webhooks"
_AUTH_TYPE_CHECK = "ck_automation_webhooks_auth_type"
_SHAPE_CHECK = "ck_automation_webhooks_auth_shape"


def upgrade() -> None:
    # 1. New nullable columns.
    op.add_column(_TABLE, sa.Column("encrypted_secret", sa.LargeBinary(), nullable=True))
    op.add_column(_TABLE, sa.Column("signature_header", sa.Text(), nullable=True))

    # 2. secret_hash becomes nullable (hmac rows carry no hash).
    op.alter_column(_TABLE, "secret_hash", existing_type=sa.Text(), nullable=True)

    # 3. Widen the auth_type CHECK.
    op.drop_constraint(_AUTH_TYPE_CHECK, _TABLE, type_="check")
    op.create_check_constraint(
        _AUTH_TYPE_CHECK,
        _TABLE,
        "auth_type IN ('token', 'hmac')",
    )

    # 4. Shape CHECK: each auth_type has exactly the columns it needs.
    op.create_check_constraint(
        _SHAPE_CHECK,
        _TABLE,
        "(auth_type = 'token' AND secret_hash IS NOT NULL AND encrypted_secret IS NULL) "
        "OR (auth_type = 'hmac' AND encrypted_secret IS NOT NULL AND signature_header IS NOT NULL)",
    )


def downgrade() -> None:
    # Reverse order. Only clean if no 'hmac' rows exist at downgrade time
    # (mirrors migration 0067's own downgrade note re: 'webhook' trigger rows).
    op.drop_constraint(_SHAPE_CHECK, _TABLE, type_="check")

    op.drop_constraint(_AUTH_TYPE_CHECK, _TABLE, type_="check")
    op.create_check_constraint(
        _AUTH_TYPE_CHECK,
        _TABLE,
        "auth_type = 'token'",
    )

    op.alter_column(_TABLE, "secret_hash", existing_type=sa.Text(), nullable=False)

    op.drop_column(_TABLE, "signature_header")
    op.drop_column(_TABLE, "encrypted_secret")
