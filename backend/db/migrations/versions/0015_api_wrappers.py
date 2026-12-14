"""Add api_wrappers table; add kind column to mcp_servers."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "mcp_servers",
        sa.Column("kind", sa.Text(), nullable=False, server_default="native_mcp"),
    )
    op.create_check_constraint(
        "mcp_servers_kind_check",
        "mcp_servers",
        "kind IN ('native_mcp', 'wrapper')",
    )

    op.create_table(
        "api_wrappers",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "mcp_server_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("transport", sa.Text(), nullable=False),
        sa.Column("base_config", postgresql.JSONB, nullable=False),
        sa.Column("token_injection", postgresql.JSONB, nullable=False),
        sa.Column(
            "operations",
            postgresql.JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.CheckConstraint(
            "transport IN ('http', 'cli_subprocess')",
            name="api_wrappers_transport_check",
        ),
    )
    op.create_index("ix_api_wrappers_mcp_server_id", "api_wrappers", ["mcp_server_id"])


def downgrade() -> None:
    op.drop_table("api_wrappers")
    op.drop_constraint("mcp_servers_kind_check", "mcp_servers", type_="check")
    op.drop_column("mcp_servers", "kind")
