"""Cut-off answers: ``messages.cut_off``, ``automation_runs.cut_off_steps``, ``answer_cut_off`` trace event.

Revision ID: 0150
Revises: 0148
Create Date: 2026-10-21

NOTE: 0149 is taken by another branch (the tool-output cap) — whichever
lands second sets its ``down_revision`` to the other (this one is written on
top of 0148 and renumbered/relinked at merge, the 0146-0148 precedent).

- ``messages.cut_off`` BOOLEAN NOT NULL DEFAULT false: an assistant message
  whose final text ended on the model's output limit and was kept as the
  answer. Continue appends to it and clears it when the
  continuation ends normally. Every existing row is false.
- ``messages.cut_off_reason`` TEXT NULL (CHECK ``length | context_window``):
  which kind — ``length`` (Continue offered) or ``context_window`` (Anthropic /
  Bedrock ``model_context_window_exceeded``: the conversation is too long for
  the model, Retry only). NULL exactly when ``cut_off`` is false.
- ``automation_runs.cut_off_steps`` INT NOT NULL DEFAULT 0: how many of the
  run's AI steps ended on the model's output limit — their
  partial output flowed on as today; the Recent runs row shows a warning.
- ``ck_audit_trace_events_event_type`` gains ``answer_cut_off`` and
  ``answer_continued`` (the first row of a Continue turn's own audit id, so
  ``retry_eligibility`` can leave that attempt out).

Downgrade: drops both columns (a stored marker is lost); restores the trace
CHECK ``NOT VALID`` (``audit_trace_events`` is append-only — the 0115 / 0125 /
0128 / 0136 / 0138 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0151"
down_revision = "0150"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Frozen as literals (0138's set), never imported from ``TraceEventType``.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("answer_cut_off", "answer_continued")


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column("cut_off", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("messages", sa.Column("cut_off_reason", sa.Text(), nullable=True))
    op.create_check_constraint(
        "ck_messages_cut_off_reason",
        "messages",
        "cut_off_reason IS NULL OR cut_off_reason IN ('length', 'context_window')",
    )
    op.add_column(
        "automation_runs",
        sa.Column("cut_off_steps", sa.Integer(), nullable=False, server_default="0"),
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
    op.drop_column("automation_runs", "cut_off_steps")
    op.drop_constraint("ck_messages_cut_off_reason", "messages", type_="check")
    op.drop_column("messages", "cut_off_reason")
    op.drop_column("messages", "cut_off")
