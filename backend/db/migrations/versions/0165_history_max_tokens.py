"""History sized by tokens: the history cost cap and the ``history_fit`` trace row.

Revision ID: 0165
Revises: 0164
Create Date: 2026-10-28

- ``system_config.history_max_tokens`` INTEGER NOT NULL DEFAULT 16000 (CHECK
  ``> 0``): the most estimated tokens of conversation history any model call of
  a chat turn may carry. Replaces the fixed 20-message window.
- ``ck_audit_trace_events_event_type`` gains ``history_fit`` (the history one
  model call was sent: counts and sizes, never text).

Downgrade: drops the column; the trace CHECK is restored ``NOT VALID``
(``audit_trace_events`` is append-only - the 0153 / 0155 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0165"
down_revision = "0164"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"
_CK = "ck_system_config_history_max_tokens"

# Frozen as literals (0155's set), never imported from ``TraceEventType``.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("history_fit",)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.add_column(
        "system_config",
        sa.Column("history_max_tokens", sa.Integer(), nullable=False, server_default="16000"),
    )
    op.create_check_constraint(_CK, "system_config", "history_max_tokens > 0")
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
    op.drop_constraint(_CK, "system_config", type_="check")
    op.drop_column("system_config", "history_max_tokens")
