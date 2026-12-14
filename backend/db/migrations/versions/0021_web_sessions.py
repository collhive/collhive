"""Add web_sessions and oidc_pending_web tables for web-chat OIDC auth."""

from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # UNLOGGED — operational state only; loss on crash is acceptable.
    op.execute("""
        CREATE UNLOGGED TABLE web_sessions (
            id                  UUID PRIMARY KEY,
            user_id             UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            csrf_token          UUID NOT NULL,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            last_active_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            absolute_expires_at TIMESTAMPTZ NOT NULL
        )
    """)
    op.execute("CREATE INDEX ix_web_sessions_user_id ON web_sessions (user_id)")
    op.execute(
        "CREATE INDEX ix_web_sessions_absolute_expires_at ON web_sessions (absolute_expires_at)"
    )

    op.execute("""
        CREATE UNLOGGED TABLE oidc_pending_web (
            state         UUID PRIMARY KEY,
            code_verifier TEXT NOT NULL,
            expires_at    TIMESTAMPTZ NOT NULL
        )
    """)
    op.execute("CREATE INDEX ix_oidc_pending_web_expires_at ON oidc_pending_web (expires_at)")


def downgrade() -> None:
    op.drop_table("oidc_pending_web")
    op.drop_table("web_sessions")
