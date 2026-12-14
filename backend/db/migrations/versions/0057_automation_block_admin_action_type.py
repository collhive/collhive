"""Extend audit_admin_actions action_type CHECK with automation_block_* values.

Revision ID: 0057
Revises: 0056
Create Date: 2026-07-03

Changes:
  Extends the ``ck_audit_admin_actions_action_type`` CHECK constraint on
  ``audit_admin_actions`` to include the three action types emitted by the
  admin automation-block CRUD API:
    automation_block_created
    automation_block_updated
    automation_block_deleted

Reversible: downgrade restores the pre-0057 CHECK.
"""

from alembic import op

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"

# Full set as of migration 0053 (the last migration to touch this CHECK).
_ACTION_VALUES_OLD = (
    "skill_drafted",
    "skill_confirmed",
    "rbac_suggested",
    "rbac_confirmed",
    "mcp_discovered",
    "config_fix_applied",
    "agent_draft",
    "provider_deleted",
    "model_created",
    "model_updated",
    "model_deleted",
    "wrapper_created",
    "wrapper_updated",
    "wrapper_deleted",
    "wrapper_discovery_drafted",
    "wrapper_operation_tested",
    "role_created",
    "role_updated",
    "role_deleted",
    "local_server_created",
    "local_server_updated",
    "local_server_deleted",
    "local_server_tools_promoted",
    "chat_policy_updated",
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + (
    "automation_block_created",
    "automation_block_updated",
    "automation_block_deleted",
)


def _check_expr(values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"action_type IN ({quoted})"


def upgrade() -> None:
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _check_expr(_ACTION_VALUES_NEW),
    )


def downgrade() -> None:
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _check_expr(_ACTION_VALUES_OLD),
    )
