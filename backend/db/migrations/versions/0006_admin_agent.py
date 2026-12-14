"""Admin agent: action_resolutions table, agent_draft action type, MCP manifests

Revision ID: 0006
Revises: 0005
Create Date: 2026-04-27

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

_OLD_ACTION_TYPES = (
    "skill_drafted",
    "skill_confirmed",
    "rbac_suggested",
    "rbac_confirmed",
    "mcp_discovered",
    "config_fix_applied",
)
_NEW_ACTION_TYPES = _OLD_ACTION_TYPES + ("agent_draft",)


def upgrade() -> None:
    # --- extend admin_actions.action_type CHECK to include agent_draft --------
    op.drop_constraint("ck_admin_actions_action_type", "admin_actions")
    values = ", ".join(f"'{v}'" for v in _NEW_ACTION_TYPES)
    op.create_check_constraint(
        "ck_admin_actions_action_type",
        "admin_actions",
        f"action_type IN ({values})",
    )

    # --- add capability manifest columns to mcp_servers ----------------------
    op.add_column("mcp_servers", sa.Column("capability_manifest", JSONB(), nullable=True))
    op.add_column(
        "mcp_servers",
        sa.Column("manifest_refreshed_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )

    # --- create admin_action_resolutions -------------------------------------
    op.create_table(
        "admin_action_resolutions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "action_id",
            UUID(as_uuid=True),
            sa.ForeignKey("admin_actions.id"),
            nullable=False,
        ),
        sa.Column("resolution", sa.Text, nullable=False),
        sa.Column("confirmed_payload", JSONB(), nullable=True),
        sa.Column("tables_written", ARRAY(sa.Text), nullable=True),
        sa.Column(
            "resolved_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "resolution IN ('confirmed', 'rejected', 'failed')",
            name="ck_admin_action_resolutions_resolution",
        ),
        sa.UniqueConstraint("action_id", name="uq_admin_action_resolutions_action_id"),
    )


def downgrade() -> None:
    op.drop_table("admin_action_resolutions")
    op.drop_column("mcp_servers", "manifest_refreshed_at")
    op.drop_column("mcp_servers", "capability_manifest")
    op.drop_constraint("ck_admin_actions_action_type", "admin_actions")
    values = ", ".join(f"'{v}'" for v in _OLD_ACTION_TYPES)
    op.create_check_constraint(
        "ck_admin_actions_action_type",
        "admin_actions",
        f"action_type IN ({values})",
    )
