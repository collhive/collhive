"""Admin-stopped sandboxes.

Revision ID: 0137
Revises: 0136
Create Date: 2026-10-18

The admin's running-sandboxes list can stop a session. Extends two closed
sets, both mirrored by constants in ``backend/db/constants.py``:

- ``ck_environment_sessions_ended_reason`` gains ``admin_stopped``
  (``EnvironmentSessionEndReason``).
- ``ck_audit_admin_actions_action_type`` gains
  ``environment_session_stopped`` (``AdminActionType``).

Self-contained: no table is created or altered, and the trace-event CHECK is
untouched.

Downgrade: ``environment_sessions`` is mutable, so its ``admin_stopped`` rows
are rewritten ``gone`` (the runner no longer has the sandbox, for a reason the
old set cannot name) and the old CHECK comes back validated.
``audit_admin_actions`` is append-only: its CHECK is restored ``NOT VALID``
(the 0115 / 0125 / 0128 / 0132 precedent).
"""

from __future__ import annotations

from alembic import op

revision = "0137"
down_revision = "0136"
branch_labels = None
depends_on = None

_SESSIONS = "environment_sessions"
_REASON_CONSTRAINT = "ck_environment_sessions_ended_reason"
# Frozen as literals (the 0135 set), never imported from the enum.
_REASONS_OLD = (
    "session_end",
    "idle",
    "lifetime",
    "force_stopped",
    "conversation_deleted",
    "run_finished",
    "start_failed",
    "gone",
    "environment_deleted",
)
_REASONS_NEW = _REASONS_OLD + ("admin_stopped",)

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"
# The 0132 set (0133-0136 did not change it).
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
    "user_debug_enabled_changed",
    "model_chain_created",
    "model_chain_updated",
    "model_chain_deleted",
    "execution_environment_created",
    "execution_environment_updated",
    "execution_environment_deleted",
    "execution_environment_build_requested",
    "execution_environment_test_requested",
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + ("environment_session_stopped",)


def _in(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.drop_constraint(_REASON_CONSTRAINT, _SESSIONS, type_="check")
    op.create_check_constraint(
        _REASON_CONSTRAINT,
        _SESSIONS,
        f"ended_reason IS NULL OR {_in('ended_reason', _REASONS_NEW)}",
    )
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT, _ACTION_TABLE, _in("action_type", _ACTION_VALUES_NEW)
    )


def downgrade() -> None:
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    # NOT VALID: existing (append-only) rows survive; new rows are checked
    # against the old set.
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _in("action_type", _ACTION_VALUES_OLD),
        postgresql_not_valid=True,
    )
    op.drop_constraint(_REASON_CONSTRAINT, _SESSIONS, type_="check")
    op.execute(f"UPDATE {_SESSIONS} SET ended_reason = 'gone' WHERE ended_reason = 'admin_stopped'")
    op.create_check_constraint(
        _REASON_CONSTRAINT,
        _SESSIONS,
        f"ended_reason IS NULL OR {_in('ended_reason', _REASONS_OLD)}",
    )
