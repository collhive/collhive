"""Admin Users surface: users.last_login_at + audit_admin_actions action_type CHECK.

Revision ID: 0098
Revises: 0097
Create Date: 2026-09-07

Two additive changes, both required by the admin Users page + tools
:

1. ``users.last_login_at`` (TIMESTAMPTZ, nullable) — distinct from the
   pre-existing ``last_seen_at`` (bumped on every authenticated request,
   ``backend/services/me.py``). ``last_login_at`` is set ONLY at the moment
   a session is actually minted — ``backend.services.auth_local.local_login``
   (every local sign-in) and ``backend.services.auth_web.upsert_sso_user``
   (every SSO sign-in, including the first JIT-provisioning one). NULL means
   "never signed in" — e.g. a freshly admin-created local user who hasn't
   followed their one-time setup link yet.

2. Extends ``ck_audit_admin_actions_action_type`` (mirrors migrations 0057 /
   0086 / 0087 / 0095's identical pattern) with the six action types the new
   admin Users service layer (``backend.services.admin_users``) and its
   tools (``backend/admin_agent/tools/users_write.py``) emit:
     user_created
     user_credential_reset
     user_deactivated
     user_reactivated
     user_role_changed
     user_deleted

Reversible: downgrade drops the column and restores the pre-0098 CHECK.
"""

import sqlalchemy as sa
from alembic import op

revision = "0098"
down_revision = "0097"
branch_labels = None
depends_on = None

_USERS = "users"
_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"

# Full set as of migration 0095 (the last migration to touch this CHECK).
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
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + (
    "user_created",
    "user_credential_reset",
    "user_deactivated",
    "user_reactivated",
    "user_role_changed",
    "user_deleted",
)


def _check_expr(values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"action_type IN ({quoted})"


def upgrade() -> None:
    op.add_column(_USERS, sa.Column("last_login_at", sa.TIMESTAMP(timezone=True), nullable=True))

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

    op.drop_column(_USERS, "last_login_at")
