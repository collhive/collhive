"""Compacting old tool results inside one answer: the answer's flag and the trace row.

Revision ID: 0173
Revises: 0172
Create Date: 2026-10-30

Decisions 2026-10-28 and 2026-10-30: inside one answer, once the context
passes 60% of the called model's window, old tool results the model has already
answered are replaced by short stubs that point at ``read_more``. An answer whose
run compacted anything shows one quiet line under it, which survives a reload
through a flag on the answer - not derived from trace rows.

* ``messages.tool_results_compacted`` (BOOLEAN NOT NULL DEFAULT false): set on the
  assistant message when the turn ends. Existing rows read as "nothing was
  compacted" (the default fills them).
* ``ck_audit_trace_events_event_type`` gains ``tool_result_compacted`` (one row per
  stubbed result: ids, the tool's name and sizes, never content).

Downgrade: drops the column (the flag goes with it) and restores the trace CHECK
``NOT VALID`` (``audit_trace_events`` is append-only - the 0153 / 0155 / 0165 /
0168 / 0172 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0173"
down_revision = "0172"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Frozen as literals (0172's set), never imported from ``TraceEventType``.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("tool_result_compacted",)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column(
            "tool_results_compacted",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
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
    op.drop_column("messages", "tool_results_compacted")
