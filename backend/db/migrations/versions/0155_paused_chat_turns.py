"""Paused chat turns: ``messages.turn_wait_reason`` and ``turn_paused``.

Revision ID: 0155
Revises: 0154
Create Date: 2026-10-22

- ``messages.turn_wait_reason`` TEXT NULL (CHECK ``tool_limit | desktop``): why
  a ``paused`` chat turn waits. NULL on every existing row and on every turn
  that is not paused. A paused turn holds no task, slot or connection: its
  state (the gathered tool calls and, for the soft limit, the question's
  numbers) is the encrypted ``messages.turn_checkpoint`` of migration 0153.
- ``ck_audit_trace_events_event_type`` gains ``turn_paused``.

Downgrade: a prompt still ``paused`` is ended (``turn_status = 'ended'``,
``heartbeat_ended`` set; its checkpoint stays so Continue is still offered),
the column is dropped, and the trace CHECK is restored ``NOT VALID``
(``audit_trace_events`` is append-only - the 0115 / 0125 / 0128 / 0136 / 0138 /
0151 / 0152 / 0153 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0155"
down_revision = "0154"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Frozen as literals (0153's set), never imported from ``TraceEventType``.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("turn_paused",)

_WAIT_CK = "ck_messages_turn_wait_reason"


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.add_column("messages", sa.Column("turn_wait_reason", sa.Text(), nullable=True))
    op.create_check_constraint(
        _WAIT_CK,
        "messages",
        "turn_wait_reason IS NULL OR turn_wait_reason IN ('tool_limit', 'desktop')",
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
    op.execute(
        "UPDATE messages SET turn_status = 'ended', heartbeat_ended = TRUE "
        "WHERE turn_status = 'paused'"
    )
    op.drop_constraint(_WAIT_CK, "messages", type_="check")
    op.drop_column("messages", "turn_wait_reason")
