"""Process lifecycle of a service.

Revision ID: 0182
Revises: 0181
Create Date: 2026-11-03

* ``services.lifecycle`` (``per_call`` | ``per_user``, default ``per_call``): how the
  service's process lives between calls. Every existing service keeps ``per_call`` (no
  behaviour change on upgrade); the service layer creates a NEW stdio MCP service
  ``per_user``. Which runtimes may be ``per_user`` is a rule of the service layer, not of
  the CHECK, so a later runtime that serves sessions only widens that rule.
* ``session_idle_seconds`` (60..86400, default 600), ``session_max_lifetime_seconds``
  (300..86400, default 3600; idle <= lifetime) and ``max_warm_sessions`` (1..64, default 5):
  the bounds of a kept-open process and how many one container keeps. Live settings,
  audited and not versioned, like the container's lease.
* ``ck_audit_admin_actions_action_type`` gains ``service_session_ended`` (an admin ended an
  employee's kept-open process).

Downgrade drops the columns and their CHECKs and restores the admin-action CHECK
``NOT VALID`` (the audit table is append-only - the 0153 / 0165 / 0168 / 0175 / 0177 /
0179 / 0180 / 0181 precedent). The action list is frozen here as a literal, never imported.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0182"
down_revision = "0181"
branch_labels = None
depends_on = None

_SERVICES = "services"
_ADMIN_TABLE = "audit_admin_actions"
_ADMIN_CK = "ck_audit_admin_actions_action_type"

# The set 0181 left, frozen as literals, then this migration's addition.
_ADMIN_OLD = (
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
    "environment_session_stopped",
    "builtin_tool_settings_updated",
    "environment_helper_deleted",
    "user_usage_visibility_changed",
    "service_created",
    "service_updated",
    "service_deleted",
    "service_build_requested",
    "service_revision_requested",
    "service_published",
    "service_secret_set",
    "service_secret_cleared",
    "service_tried",
    "service_container_stopped",
    "tool_ask_mode_changed",
    "automation_step_tools_approved",
    "definition_imported",
    "definition_source_created",
    "definition_source_updated",
    "definition_source_deleted",
    "definition_source_token_set",
    "definition_source_token_cleared",
    "definition_updated",
    "service_tool_settings_updated",
    "service_tools_read",
)
_ADMIN_NEW = _ADMIN_OLD + ("service_session_ended",)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(f"'{v}'" for v in values)})"


def upgrade() -> None:
    op.add_column(
        _SERVICES,
        sa.Column("lifecycle", sa.Text(), nullable=False, server_default="per_call"),
    )
    op.add_column(
        _SERVICES,
        sa.Column("session_idle_seconds", sa.Integer(), nullable=False, server_default="600"),
    )
    op.add_column(
        _SERVICES,
        sa.Column(
            "session_max_lifetime_seconds", sa.Integer(), nullable=False, server_default="3600"
        ),
    )
    op.add_column(
        _SERVICES,
        sa.Column("max_warm_sessions", sa.Integer(), nullable=False, server_default="5"),
    )
    op.create_check_constraint(
        "ck_services_lifecycle", _SERVICES, _in("lifecycle", ("per_call", "per_user"))
    )
    op.create_check_constraint(
        "ck_services_session_idle", _SERVICES, "session_idle_seconds BETWEEN 60 AND 86400"
    )
    op.create_check_constraint(
        "ck_services_session_max_lifetime",
        _SERVICES,
        "session_max_lifetime_seconds BETWEEN 300 AND 86400",
    )
    op.create_check_constraint(
        "ck_services_max_warm_sessions", _SERVICES, "max_warm_sessions BETWEEN 1 AND 64"
    )
    op.create_check_constraint(
        "ck_services_session_idle_within_lifetime",
        _SERVICES,
        "session_idle_seconds <= session_max_lifetime_seconds",
    )
    op.drop_constraint(_ADMIN_CK, _ADMIN_TABLE, type_="check")
    op.create_check_constraint(_ADMIN_CK, _ADMIN_TABLE, _in("action_type", _ADMIN_NEW))


def downgrade() -> None:
    op.drop_constraint(_ADMIN_CK, _ADMIN_TABLE, type_="check")
    op.create_check_constraint(
        _ADMIN_CK, _ADMIN_TABLE, _in("action_type", _ADMIN_OLD), postgresql_not_valid=True
    )
    for name in (
        "ck_services_session_idle_within_lifetime",
        "ck_services_max_warm_sessions",
        "ck_services_session_max_lifetime",
        "ck_services_session_idle",
        "ck_services_lifecycle",
    ):
        op.drop_constraint(name, _SERVICES, type_="check")
    for column in (
        "max_warm_sessions",
        "session_max_lifetime_seconds",
        "session_idle_seconds",
        "lifecycle",
    ):
        op.drop_column(_SERVICES, column)
