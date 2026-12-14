"""Extend admin_actions action_type CHECK with wrapper_operation_tested."""

from alembic import op

revision = "0020"
down_revision = "0019"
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
    "model_updated",
    "wrapper_created",
    "wrapper_updated",
    "wrapper_deleted",
    "wrapper_discovery_drafted",
)
_NEW_ACTION_TYPES = _OLD_ACTION_TYPES + ("wrapper_operation_tested",)
_CONSTRAINT = "ck_admin_actions_action_type"


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "admin_actions")
    values = ", ".join(f"'{v}'" for v in _NEW_ACTION_TYPES)
    op.create_check_constraint(_CONSTRAINT, "admin_actions", f"action_type IN ({values})")


def downgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "admin_actions")
    values = ", ".join(f"'{v}'" for v in _OLD_ACTION_TYPES)
    op.create_check_constraint(_CONSTRAINT, "admin_actions", f"action_type IN ({values})")
