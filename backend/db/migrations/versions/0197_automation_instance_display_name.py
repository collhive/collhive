"""An enabled blueprint's instance gets a name of its own.

Revision ID: 0197
Revises: 0196
Create Date: 2026-11-24

Decision 2026-11-24: an employee who enabled an admin blueprint can give their
instance a name that only they see; the shared blueprint's name is untouched.

* ``automation_instances.display_name`` (TEXT, nullable): NULL means "use the blueprint's
  name". The effective name everywhere is ``COALESCE(instance.display_name,
  blueprint.display_name)``. A non-NULL value is never blank (``ck_automation_instances_
  display_name_not_blank``); clearing the name stores NULL.

* ``ck_audit_trace_events_event_type`` gains ``automation_renamed`` (an employee's
  rename writes a trace row with the automation or instance id and the old and new name; an
  admin's rename keeps its ``audit_admin_actions`` row).

No backfill: every existing instance keeps following its blueprint. Downgrade drops the
column (the employees' own names go with it).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0197"
down_revision = "0196"
branch_labels = None
depends_on = None

_CHECK = "ck_automation_instances_display_name_not_blank"
_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Frozen as literals (the set 0196 left), never imported from the enum.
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
    "tool_ask_granted",
    "tool_ask_revoked",
)
_TRACE_NEW_VALUES = (*_TRACE_OLD_VALUES, "automation_renamed")


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.add_column("automation_instances", sa.Column("display_name", sa.Text(), nullable=True))
    op.create_check_constraint(
        _CHECK, "automation_instances", "display_name IS NULL OR btrim(display_name) <> ''"
    )
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_NEW_VALUES)})"
    )


def downgrade() -> None:
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_OLD_VALUES)}) NOT VALID"
    )
    op.drop_constraint(_CHECK, "automation_instances", type_="check")
    op.drop_column("automation_instances", "display_name")
