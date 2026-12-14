"""Add users.debug_enabled + the user_debug_enabled_changed admin action.

Revision ID: 0120
Revises: 0119
Create Date: 2026-10-06

a per-user "Show debug" grant, set by an admin, and
the ONLY gate on the stream-only debug payloads (``llm_request_payload`` /
``llm_response_payload``) on the chat and Admin Assistant WebSockets. It
replaces the old ``DEV_AUTH_BYPASS`` + dev-seed-user rule (decided
2026-10-06, maintainer); the dev-bypass seed admin gets the flag from
``get_or_create_dev_admin`` instead.

Two changes:

- ``users.debug_enabled BOOLEAN NOT NULL DEFAULT false`` — nobody, admin or
  employee, has it by default; every existing row is backfilled ``false`` by
  the server default.
- ``ck_audit_admin_actions_action_type`` gains ``user_debug_enabled_changed``
  (mirrors ``AdminActionType`` in ``backend/db/constants.py``), the row
  ``backend.services.admin_users.set_debug_enabled`` writes.

Downgrade drops the column and restores the previous action-type CHECK
``NOT VALID`` (the 0114 precedent): ``audit_admin_actions`` is append-only,
so a ``user_debug_enabled_changed`` row written while 0120 was applied can
never be removed — existing rows stay, only new ones are checked.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0120"
down_revision = "0119"
branch_labels = None
depends_on = None

_USERS = "users"
_COLUMN = "debug_enabled"

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"
# Frozen as literals (the 0114 set — nothing between 0114 and 0119 changed
# it), never imported from ``AdminActionType``: a later change to the enum
# must arrive through its own migration.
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
    "persona_created",
    "persona_updated",
    "persona_deleted",
    "persona_skill_attached",
    "persona_skill_detached",
    "persona_granted",
    "persona_revoked",
    "blueprint_created",
    "blueprint_updated",
    "blueprint_deleted",
    "blueprint_published",
    "blueprint_unpublished",
    "persona_automation_attached",
    "persona_automation_detached",
    "user_created",
    "user_credential_reset",
    "user_deactivated",
    "user_reactivated",
    "user_role_changed",
    "user_deleted",
    "user_persona_connected",
    "user_persona_disconnected",
    "security_profile_created",
    "security_profile_updated",
    "security_profile_deleted",
    "user_security_profile_changed",
    "persona_server_attached",
    "persona_server_updated",
    "persona_server_detached",
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + ("user_debug_enabled_changed",)


def _check_expr(values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"action_type IN ({quoted})"


def upgrade() -> None:
    op.add_column(
        _USERS,
        sa.Column(_COLUMN, sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, _check_expr(_ACTION_VALUES_NEW))


def downgrade() -> None:
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    # NOT VALID: existing (append-only) user_debug_enabled_changed audit rows
    # survive; new rows are checked against the old set.
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _check_expr(_ACTION_VALUES_OLD),
        postgresql_not_valid=True,
    )

    op.drop_column(_USERS, _COLUMN)
