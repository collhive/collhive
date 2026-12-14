"""Add local MCP server support: local kind, nullable base_url, local_mcp_servers table.

Revision ID: 0045
Revises: 0044
Create Date: 2026-06-19

Changes:
  1. Extends ``mcp_servers.kind`` CHECK to allow 'local' in addition to
     'native_mcp' and 'wrapper'.
  2. Makes ``mcp_servers.base_url`` nullable (local servers have no endpoint).
  3. Adds a new CHECK enforcing ``base_url IS NOT NULL`` for non-local kinds
     (``kind = 'local' OR base_url IS NOT NULL``).
  4. Creates the ``local_mcp_servers`` 1:1 sidecar table keyed on the parent
     ``mcp_servers.id`` (ON DELETE CASCADE), holding the launch config and the
     admin-declared tool manifest for local stdio MCP servers.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None

_KIND_CHECK_OLD = "mcp_servers_kind_check"
_KIND_CHECK_NEW = "mcp_servers_kind_check"  # same name — we drop+recreate

_BASE_URL_CHECK = "ck_mcp_servers_base_url_required"


def upgrade() -> None:
    # 1. Extend the kind CHECK to include 'local'.
    op.drop_constraint(_KIND_CHECK_OLD, "mcp_servers", type_="check")
    op.create_check_constraint(
        _KIND_CHECK_NEW,
        "mcp_servers",
        "kind IN ('native_mcp', 'wrapper', 'local')",
    )

    # 2. Make base_url nullable (local servers have no endpoint URL).
    op.alter_column("mcp_servers", "base_url", nullable=True)

    # 3. Add CHECK: base_url must be set for non-local kinds.
    op.create_check_constraint(
        _BASE_URL_CHECK,
        "mcp_servers",
        "kind = 'local' OR base_url IS NOT NULL",
    )

    # 4. Create local_mcp_servers sidecar table.
    op.create_table(
        "local_mcp_servers",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("command", sa.Text(), nullable=False),
        sa.Column(
            "args",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column("env", postgresql.JSONB(), nullable=True),
        sa.Column("declared_manifest", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )


def downgrade() -> None:
    # 4. Drop sidecar table.
    op.drop_table("local_mcp_servers")

    # 3. Drop the base_url required CHECK.
    op.drop_constraint(_BASE_URL_CHECK, "mcp_servers", type_="check")

    # 2. Restore base_url as NOT NULL.
    #    Any local rows would violate the constraint; downgrade assumes they've
    #    been removed first (or that this is a clean test database).
    op.alter_column("mcp_servers", "base_url", nullable=False)

    # 1. Restore the old kind CHECK (native_mcp | wrapper only).
    op.drop_constraint(_KIND_CHECK_NEW, "mcp_servers", type_="check")
    op.create_check_constraint(
        _KIND_CHECK_OLD,
        "mcp_servers",
        "kind IN ('native_mcp', 'wrapper')",
    )
