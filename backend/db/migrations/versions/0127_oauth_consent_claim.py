"""Bind the MCP OAuth consent result to the user who started it.

Revision ID: 0127
Revises: 0126
Create Date: 2026-10-07

The callback (``/api/oauth/mcp/{server_id}/callback``) no longer writes
``oauth_tokens``. It does the code exchange and keeps the result UNCLAIMED on
the pending row; the app that started the consent claims it with an
authenticated call (``POST /api/oauth/consents/claim``), and the token is
stored only when the caller is the row's ``user_id``.

``oauth_consent_pending`` gains:

- ``result_ciphertext`` BYTEA NULL — the exchange result (access and refresh
  token, expiry, granted scopes) as one JSON document, ``pgp_sym_encrypt``-ed
  under the same ``PGCRYPTO_KEY`` as ``oauth_tokens``. Never plaintext at rest.
- ``claim_handle_sha256`` TEXT NULL, UNIQUE — the sha256 of the one-time claim
  handle handed to the window that completed the callback. The handle itself
  is never stored.
- ``completed_at`` TIMESTAMPTZ NULL — when the callback stored the result.

CHECK ``ck_oauth_consent_pending_result_complete``: the three are all NULL (a
consent in flight) or all set (a result waiting for its claim).

``audit_oauth_events.event_type`` gains ``consent_claim_refused`` — a claim by
someone other than the user who started the consent (the result is discarded).

Downgrade drops the three columns (any unclaimed result is lost — the consent
is simply started again) and restores the narrower event-type CHECK
``NOT VALID`` (the 0115/0119 precedent): ``audit_oauth_events`` is append-only,
so a ``consent_claim_refused`` row written while 0127 was applied can never be
removed — existing rows stay, only new ones are checked.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0127"
down_revision = "0126"
branch_labels = None
depends_on = None

# Frozen as literals, never imported from the StrEnum.
_OLD_EVENT_TYPES = (
    "consent_initial",
    "consent_renewal",
    "consent_scope_expansion",
    "consent_declined",
    "token_disconnected",
    "token_refresh_failed",
    "oauth_missing_scope_observed",
)
_NEW_EVENT_TYPES = (*_OLD_EVENT_TYPES, "consent_claim_refused")
_EVENT_CHECK = "audit_oauth_events_event_type_check"
_RESULT_CHECK = "ck_oauth_consent_pending_result_complete"
_HANDLE_UNIQUE = "uq_oauth_consent_pending_claim_handle_sha256"


def _event_check(values: tuple[str, ...]) -> str:
    return "event_type IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.add_column(
        "oauth_consent_pending", sa.Column("result_ciphertext", sa.LargeBinary(), nullable=True)
    )
    op.add_column(
        "oauth_consent_pending", sa.Column("claim_handle_sha256", sa.Text(), nullable=True)
    )
    op.add_column(
        "oauth_consent_pending",
        sa.Column("completed_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.create_unique_constraint(_HANDLE_UNIQUE, "oauth_consent_pending", ["claim_handle_sha256"])
    op.create_check_constraint(
        _RESULT_CHECK,
        "oauth_consent_pending",
        "(completed_at IS NULL AND result_ciphertext IS NULL"
        " AND claim_handle_sha256 IS NULL)"
        " OR (completed_at IS NOT NULL AND result_ciphertext IS NOT NULL"
        " AND claim_handle_sha256 IS NOT NULL)",
    )
    op.execute(f"ALTER TABLE audit_oauth_events DROP CONSTRAINT {_EVENT_CHECK}")
    op.execute(
        f"ALTER TABLE audit_oauth_events ADD CONSTRAINT {_EVENT_CHECK}"
        f" CHECK ({_event_check(_NEW_EVENT_TYPES)})"
    )


def downgrade() -> None:
    op.execute(f"ALTER TABLE audit_oauth_events DROP CONSTRAINT {_EVENT_CHECK}")
    op.execute(
        f"ALTER TABLE audit_oauth_events ADD CONSTRAINT {_EVENT_CHECK}"
        f" CHECK ({_event_check(_OLD_EVENT_TYPES)}) NOT VALID"
    )
    op.drop_constraint(_RESULT_CHECK, "oauth_consent_pending", type_="check")
    op.drop_constraint(_HANDLE_UNIQUE, "oauth_consent_pending", type_="unique")
    for column in ("completed_at", "claim_handle_sha256", "result_ciphertext"):
        op.drop_column("oauth_consent_pending", column)
