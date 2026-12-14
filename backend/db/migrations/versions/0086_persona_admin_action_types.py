"""Extend audit_admin_actions action_type CHECK with persona_* values.

Revision ID: 0086
Revises: 0085
Create Date: 2026-08-31

Changes:
  Extends the ``ck_audit_admin_actions_action_type`` CHECK constraint on
  ``audit_admin_actions`` to include the five action types emitted by the
  new admin Personas domain (service layer +
  REST API + Admin Control tools):
    persona_created
    persona_updated
    persona_deleted
    persona_skill_attached
    persona_skill_detached

Mirrors migration 0057's pattern (the last CHECK-extending migration for
this constraint) exactly. Reversible: downgrade restores the pre-0086
CHECK.
"""

from alembic import op

revision = "0086"
down_revision = "0085"
branch_labels = None
depends_on = None

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"

# Full set as of migration 0057 (the last migration to touch this CHECK).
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
    "automation_block_created",
    "automation_block_updated",
    "automation_block_deleted",
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + (
    "persona_created",
    "persona_updated",
    "persona_deleted",
    "persona_skill_attached",
    "persona_skill_detached",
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
