"""Generalize web_sessions + oidc_pending_web for native bearer auth; add native_auth_codes.

- web_sessions: add transport TEXT NOT NULL DEFAULT 'cookie' (CHECK cookie|bearer) + platform TEXT NULL.
- oidc_pending_web: add return_url TEXT NULL + platform TEXT NULL.
- native_auth_codes: new UNLOGGED table for single-use, short-TTL auth-code handoff.

Revision ID: 0041
Revises: 0040
Create Date: 2026-06-11

"""

import sqlalchemy as sa
from alembic import op

revision = "0041"
down_revision = "0040"
branch_labels = None
depends_on = None

_WS_TRANSPORT_CHECK = "ck_web_sessions_transport"
_WS_TABLE = "web_sessions"
_PENDING_TABLE = "oidc_pending_web"
_CODES_TABLE = "native_auth_codes"
_TRANSPORT_VALUES = ("cookie", "bearer")


def _transport_check_expr() -> str:
    csv = ", ".join(f"'{v}'" for v in _TRANSPORT_VALUES)
    return f"transport IN ({csv})"


def upgrade() -> None:
    # ── web_sessions: add transport + platform ────────────────────────────────
    op.add_column(
        _WS_TABLE,
        sa.Column("transport", sa.Text, nullable=False, server_default="cookie"),
    )
    op.execute(
        f"ALTER TABLE {_WS_TABLE} ADD CONSTRAINT {_WS_TRANSPORT_CHECK} "
        f"CHECK ({_transport_check_expr()})"
    )
    op.add_column(_WS_TABLE, sa.Column("platform", sa.Text, nullable=True))

    # ── oidc_pending_web: add return_url + platform ───────────────────────────
    op.add_column(_PENDING_TABLE, sa.Column("return_url", sa.Text, nullable=True))
    op.add_column(_PENDING_TABLE, sa.Column("platform", sa.Text, nullable=True))

    # ── native_auth_codes: new UNLOGGED table ─────────────────────────────────
    op.execute(f"""
        CREATE UNLOGGED TABLE {_CODES_TABLE} (
            code       UUID PRIMARY KEY,
            user_id    UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            platform   TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires_at TIMESTAMPTZ NOT NULL
        )
    """)
    op.execute(f"CREATE INDEX ix_native_auth_codes_expires_at ON {_CODES_TABLE} (expires_at)")
    op.execute(f"CREATE INDEX ix_native_auth_codes_user_id ON {_CODES_TABLE} (user_id)")


def downgrade() -> None:
    # ── native_auth_codes: drop ───────────────────────────────────────────────
    op.drop_table(_CODES_TABLE)

    # ── oidc_pending_web: drop added columns ──────────────────────────────────
    op.drop_column(_PENDING_TABLE, "platform")
    op.drop_column(_PENDING_TABLE, "return_url")

    # ── web_sessions: drop transport + platform ───────────────────────────────
    op.drop_column(_WS_TABLE, "platform")
    op.execute(f"ALTER TABLE {_WS_TABLE} DROP CONSTRAINT {_WS_TRANSPORT_CHECK}")
    op.drop_column(_WS_TABLE, "transport")
