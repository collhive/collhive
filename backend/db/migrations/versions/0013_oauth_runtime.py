"""Add last_refreshed_at to oauth_tokens; create audit_oauth_events table."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "oauth_tokens",
        sa.Column("last_refreshed_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )

    op.create_table(
        "audit_oauth_events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "timestamp",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id"),
            nullable=False,
        ),
        sa.Column(
            "mcp_server_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id"),
            nullable=False,
        ),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB, nullable=True),
        sa.CheckConstraint(
            "event_type IN ("
            "'consent_initial', 'consent_renewal', 'consent_scope_expansion', "
            "'consent_declined', 'token_disconnected', 'token_refresh_failed'"
            ")",
            name="audit_oauth_events_event_type_check",
        ),
    )
    op.create_index("ix_audit_oauth_events_timestamp", "audit_oauth_events", ["timestamp"])
    op.create_index("ix_audit_oauth_events_user_id", "audit_oauth_events", ["user_id"])
    op.create_index("ix_audit_oauth_events_mcp_server_id", "audit_oauth_events", ["mcp_server_id"])
    op.create_index("ix_audit_oauth_events_event_type", "audit_oauth_events", ["event_type"])


def downgrade() -> None:
    op.drop_table("audit_oauth_events")
    op.drop_column("oauth_tokens", "last_refreshed_at")
