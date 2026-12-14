"""Approve and don't ask again: per-employee tool grants.

Revision ID: 0193
Revises: 0192
Create Date: 2026-11-23

Decisions 2026-11-23: an employee can answer a tool's "ask before running"
card with Approve and don't ask again, which records a grant for THIS user, THIS tool
(any arguments), until the employee or an admin revokes it. A security profile can
forbid it, and an admin's own per-tool Ask always wins.

* user_tool_ask_grants (id, user_id FK users CASCADE, mcp_server_id FK
  mcp_servers CASCADE, mcp_tool, created_at; unique on the triple).
* security_profiles.allow_dont_ask_again BOOLEAN NOT NULL DEFAULT true: every
  existing profile keeps allowing it.
* ck_audit_trace_events_event_type gains tool_ask_granted and tool_ask_revoked.
* ck_audit_admin_actions_action_type gains tool_ask_grant_revoked.

Downgrade: drops the table and the column (the grants go with them) and restores the two
audit CHECKs NOT VALID (the audit tables are append-only - the 0177 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0193"
down_revision = "0192"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"
_ADMIN_TABLE = "audit_admin_actions"
_ADMIN_CK = "ck_audit_admin_actions_action_type"

# Frozen as literals (the set 0192 left), never imported from the enums.
_TRACE_OLD_VALUES = (
    "group_routed",
    "clarification_requested",
    "rbac_check",
    "rbac_denied",
    "skill_selected",
    "identity_proxied",
    "tool_called",
    "tool_result",
    "response_synthesized",
    "error",
    "direct_answer",
    "llm_retrying",
    "llm_fallback",
    "llm_request_payload",
    "llm_response_payload",
    "output_validation_retry",
    "policy_blocked",
    "autonomy_denied",
    "step_limit_reached",
    "admin_confirm",
    "undeclared_tool_denied",
    "skill_unavailable",
    "persona_consulted",
    "tool_selected",
    "tool_call_deduplicated",
    "turn_error",
    "llm_stream_regenerated",
    "llm_fallback_skipped",
    "llm_step_models",
    "tool_limit_paused",
    "environment_session_started",
    "environment_session_ended",
    "environment_session_refused",
    "llm_refused",
    "environment_file_in",
    "environment_file_out",
    "answer_cut_off",
    "answer_continued",
    "turn_resumed",
    "turn_stopped",
    "turn_paused",
    "history_fit",
    "user_choice",
    "conversation_summarised",
    "conversation_summary_failed",
    "tool_result_compacted",
    "service_call",
    "tool_confirm",
)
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
    "user_usage_visibility_changed",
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
    "service_session_ended",
    "sandbox_runner_created",
    "sandbox_runner_updated",
    "sandbox_runner_deleted",
    "sandbox_runner_token_set",
    "sandbox_runner_token_cleared",
    "sandbox_runner_default_changed",
    "environment_runner_changed",
    "service_runner_changed",
    "group_created",
    "group_renamed",
    "group_deleted",
    "group_member_added",
    "group_member_removed",
    "group_persona_connected",
    "group_persona_disconnected",
    "group_security_profile_changed",
    "group_precedence_changed",
    "group_debug_enabled_changed",
    "group_usage_visibility_changed",
    "group_admin_flag_changed",
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("tool_ask_granted", "tool_ask_revoked")
_ADMIN_NEW = _ADMIN_OLD + ("tool_ask_grant_revoked",)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.create_table(
        "user_tool_ask_grants",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "mcp_server_id",
            UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("mcp_tool", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "user_id", "mcp_server_id", "mcp_tool", name="uq_user_tool_ask_grants_user_tool"
        ),
    )
    op.add_column(
        "security_profiles",
        sa.Column(
            "allow_dont_ask_again", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
    )
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_NEW_VALUES)})"
    )
    op.execute(f'ALTER TABLE "{_ADMIN_TABLE}" DROP CONSTRAINT "{_ADMIN_CK}"')
    op.execute(
        f'ALTER TABLE "{_ADMIN_TABLE}" ADD CONSTRAINT "{_ADMIN_CK}" '
        f"CHECK ({_in_expr('action_type', _ADMIN_NEW)})"
    )


def downgrade() -> None:
    op.execute(f'ALTER TABLE "{_ADMIN_TABLE}" DROP CONSTRAINT "{_ADMIN_CK}"')
    op.execute(
        f'ALTER TABLE "{_ADMIN_TABLE}" ADD CONSTRAINT "{_ADMIN_CK}" '
        f"CHECK ({_in_expr('action_type', _ADMIN_OLD)}) NOT VALID"
    )
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_OLD_VALUES)}) NOT VALID"
    )
    op.drop_column("security_profiles", "allow_dont_ask_again")
    op.drop_table("user_tool_ask_grants")
