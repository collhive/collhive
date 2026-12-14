"""Add oauth_consent_pending (UNLOGGED — short-lived CSRF state rows)."""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE UNLOGGED TABLE oauth_consent_pending (
            state                    UUID PRIMARY KEY,
            user_id                  UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            mcp_server_id            UUID NOT NULL REFERENCES mcp_servers(id) ON DELETE CASCADE,
            original_request_context JSONB NOT NULL,
            expires_at               TIMESTAMPTZ NOT NULL
        )
    """)
    op.create_index(
        "ix_oauth_consent_pending_expires_at",
        "oauth_consent_pending",
        ["expires_at"],
    )


def downgrade() -> None:
    op.drop_table("oauth_consent_pending")
