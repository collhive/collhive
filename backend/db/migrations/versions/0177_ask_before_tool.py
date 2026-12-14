"""Ask before a tool runs: per-tool setting, workspace default, step approvals.

Revision ID: 0177
Revises: 0176
Create Date: 2026-10-31

Decisions 2026-10-31: every tool gets an "Ask before running" setting
(Default / Ask / Don't ask) and a workspace default decides what Default means;
a tool that asks pauses the chat turn (reusing paused turns) until the
employee approves or declines; an unattended automation step may run such a tool
only if its owner pre-approved it for that step.

* ``tool_ask_settings`` (``mcp_server_id`` FK CASCADE, ``mcp_tool``, ``mode``
  ``ask | dont_ask``, ``updated_at``; PK = the pair): a tool with no row is on
  Default. One table for every kind of tool - each is a tool of an
  ``mcp_servers`` row. A row is never pruned when its tool leaves the manifest.
* ``system_config.ask_before_tool`` (``write_tools | destructive_only | never``),
  default and backfill ``write_tools``: an upgraded installation starts asking
  before every tool that is not read-only. Relax it workspace-wide on System ->
  Chat & Data, or per tool on the tool's server page.
* ``automation_step_tool_approvals`` (``step_id`` FK CASCADE, ``mcp_server_id``
  FK CASCADE, ``mcp_tool``, ``approved_by`` FK users CASCADE, ``approved_at``):
  the owner's pre-approval of a tool for one step of their own automation.
* ``ck_messages_turn_wait_reason`` gains ``tool_confirm``.
* ``ck_audit_trace_events_event_type`` gains ``tool_confirm``.
* ``ck_audit_admin_actions_action_type`` gains ``tool_ask_mode_changed`` (an admin
  set a tool's own setting) and ``automation_step_tools_approved`` (an employee
  pre-approved tools for a step of their own automation).

Downgrade: drops the three structures (the settings and approvals go with them);
a paused turn waiting on a tool card ends (the 0155 / 0168 precedent) and the
trace and admin-action CHECKs are restored ``NOT VALID`` (the audit tables are append-only -
the 0153 / 0155 / 0165 / 0168 / 0175 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0177"
down_revision = "0176"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"
_WAIT_CK = "ck_messages_turn_wait_reason"
_ASK_CK = "ck_system_config_ask_before_tool"
_ADMIN_TABLE = "audit_admin_actions"
_ADMIN_CK = "ck_audit_admin_actions_action_type"

# Frozen as literals (0175's set; 0176 does not change it), never imported from ``TraceEventType``.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("tool_confirm",)

# Frozen as literals: the set 0176 left, then this migration's additions.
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
)
_ADMIN_NEW = _ADMIN_OLD + ("tool_ask_mode_changed", "automation_step_tools_approved")

_WAIT_OLD = ("tool_limit", "desktop", "user_choice")
_WAIT_NEW = _WAIT_OLD + ("tool_confirm",)
_ASK_VALUES = ("write_tools", "destructive_only", "never")


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def _admin_in(values: tuple[str, ...]) -> str:
    return f"action_type IN ({', '.join(f"'{v}'" for v in values)})"


def upgrade() -> None:
    op.create_table(
        "tool_ask_settings",
        sa.Column(
            "mcp_server_id",
            UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("mcp_tool", sa.Text(), primary_key=True),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(_in_expr("mode", ("ask", "dont_ask")), name="ck_tool_ask_mode"),
    )
    op.add_column(
        "system_config",
        sa.Column(
            "ask_before_tool", sa.Text(), nullable=False, server_default=sa.text("'write_tools'")
        ),
    )
    op.create_check_constraint(_ASK_CK, "system_config", _in_expr("ask_before_tool", _ASK_VALUES))
    op.create_table(
        "automation_step_tool_approvals",
        sa.Column(
            "step_id",
            UUID(as_uuid=True),
            sa.ForeignKey("automation_steps.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "mcp_server_id",
            UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("mcp_tool", sa.Text(), primary_key=True),
        sa.Column("approved_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE")),
        sa.Column(
            "approved_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.drop_constraint(_WAIT_CK, "messages", type_="check")
    op.create_check_constraint(
        _WAIT_CK,
        "messages",
        f"turn_wait_reason IS NULL OR {_in_expr('turn_wait_reason', _WAIT_NEW)}",
    )
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_NEW_VALUES)})"
    )
    op.drop_constraint(_ADMIN_CK, _ADMIN_TABLE, type_="check")
    op.create_check_constraint(_ADMIN_CK, _ADMIN_TABLE, _admin_in(_ADMIN_NEW))


def downgrade() -> None:
    op.drop_constraint(_ADMIN_CK, _ADMIN_TABLE, type_="check")
    op.create_check_constraint(
        _ADMIN_CK, _ADMIN_TABLE, _admin_in(_ADMIN_OLD), postgresql_not_valid=True
    )
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_OLD_VALUES)}) NOT VALID"
    )
    op.execute(
        "UPDATE messages SET turn_status = 'ended', turn_wait_reason = NULL, "
        "turn_checkpoint = NULL, heartbeat_ended = TRUE WHERE turn_wait_reason = 'tool_confirm'"
    )
    op.drop_constraint(_WAIT_CK, "messages", type_="check")
    op.create_check_constraint(
        _WAIT_CK,
        "messages",
        f"turn_wait_reason IS NULL OR {_in_expr('turn_wait_reason', _WAIT_OLD)}",
    )
    op.drop_table("automation_step_tool_approvals")
    op.drop_constraint(_ASK_CK, "system_config", type_="check")
    op.drop_column("system_config", "ask_before_tool")
    op.drop_table("tool_ask_settings")
