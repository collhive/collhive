"""Detached chat turns: turn status, per-call checkpoint, Stop, per-user cap.

Revision ID: 0153
Revises: 0152
Create Date: 2026-10-22

- ``messages.turn_status`` TEXT NULL (CHECK ``queued | running | paused |
  ended``): a chat turn's explicit state, on its prompt (a user message). NULL
  on every existing row and on assistant messages (a prompt stored before this
  is judged by its heartbeat as before).
- ``messages.turn_checkpoint`` BYTEA NULL: the running turn's per-call
  checkpoint (the ``resume_state`` JSON plus the call in flight), encrypted
  with the user's key, on the prompt. NULL on every existing row.
- ``ck_messages_cut_off_reason`` gains ``stopped`` (an answer the user stopped
  while it was being written).
- ``ck_audit_trace_events_event_type`` gains ``turn_stopped``.
- ``system_config.chat_user_running_turns_limit`` INT NOT NULL DEFAULT 5
  (CHECK 1..100): the most chat turns one user may have running at once.

Downgrade: drops the columns (a stored checkpoint is lost); a ``stopped``
answer becomes ``length`` (Continue still works on it) before the CHECK is
restored; the trace CHECK is restored ``NOT VALID`` (``audit_trace_events`` is
append-only - the 0115 / 0125 / 0128 / 0136 / 0138 / 0151 / 0152 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0153"
down_revision = "0152"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Frozen as literals (0152's set), never imported from ``TraceEventType``.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("turn_stopped",)

_CUT_OFF_CK = "ck_messages_cut_off_reason"
_STATUS_CK = "ck_messages_turn_status"
_LIMIT_CK = "ck_system_config_chat_user_running_turns_limit"


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.add_column("messages", sa.Column("turn_status", sa.Text(), nullable=True))
    op.create_check_constraint(
        _STATUS_CK,
        "messages",
        "turn_status IS NULL OR turn_status IN ('queued', 'running', 'paused', 'ended')",
    )
    op.add_column("messages", sa.Column("turn_checkpoint", sa.LargeBinary(), nullable=True))
    op.drop_constraint(_CUT_OFF_CK, "messages", type_="check")
    op.create_check_constraint(
        _CUT_OFF_CK,
        "messages",
        "cut_off_reason IS NULL OR cut_off_reason IN ('length', 'context_window', 'stopped')",
    )
    op.add_column(
        "system_config",
        sa.Column(
            "chat_user_running_turns_limit",
            sa.Integer(),
            nullable=False,
            server_default="5",
        ),
    )
    op.create_check_constraint(
        _LIMIT_CK, "system_config", "chat_user_running_turns_limit BETWEEN 1 AND 100"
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
    op.drop_constraint(_LIMIT_CK, "system_config", type_="check")
    op.drop_column("system_config", "chat_user_running_turns_limit")
    op.execute("UPDATE messages SET cut_off_reason = 'length' WHERE cut_off_reason = 'stopped'")
    op.drop_constraint(_CUT_OFF_CK, "messages", type_="check")
    op.create_check_constraint(
        _CUT_OFF_CK,
        "messages",
        "cut_off_reason IS NULL OR cut_off_reason IN ('length', 'context_window')",
    )
    op.drop_column("messages", "turn_checkpoint")
    op.drop_constraint(_STATUS_CK, "messages", type_="check")
    op.drop_column("messages", "turn_status")
