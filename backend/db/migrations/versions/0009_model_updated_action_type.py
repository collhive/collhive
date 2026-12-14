"""Add model_updated to admin_actions.action_type CHECK constraint

Revision ID: 0009
Revises: 0008
Create Date: 2026-05-15

"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

_OLD_ACTION_TYPES = (
    "skill_drafted",
    "skill_confirmed",
    "rbac_suggested",
    "rbac_confirmed",
    "mcp_discovered",
    "config_fix_applied",
    "agent_draft",
    "provider_deleted",
    "model_created",
    "model_deleted",
)
_NEW_ACTION_TYPES = _OLD_ACTION_TYPES + ("model_updated",)


def upgrade() -> None:
    op.drop_constraint("ck_admin_actions_action_type", "admin_actions")
    values = ", ".join(f"'{v}'" for v in _NEW_ACTION_TYPES)
    op.create_check_constraint(
        "ck_admin_actions_action_type",
        "admin_actions",
        f"action_type IN ({values})",
    )


def downgrade() -> None:
    op.drop_constraint("ck_admin_actions_action_type", "admin_actions")
    values = ", ".join(f"'{v}'" for v in _OLD_ACTION_TYPES)
    op.create_check_constraint(
        "ck_admin_actions_action_type",
        "admin_actions",
        f"action_type IN ({values})",
    )
