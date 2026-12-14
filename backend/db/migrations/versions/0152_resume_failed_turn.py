"""Resume a failed turn: ``messages.resume_state``, ``turn_resumed`` trace event.

Revision ID: 0152
Revises: 0151
Create Date: 2026-10-22

- ``messages.resume_state`` BYTEA NULL: on the error reply of a chat turn that
  failed with a retryable code after at least one tool call, the gathered
  calls and the results the model was sent (capped), as JSON
  encrypted with the user's key like ``content`` (``backend.agents.resume``).
  A ``resume_of`` turn replays it instead of re-running the calls. NULL on
  every existing row and on every other message; cleared when a later attempt
  of the prompt is answered.
- ``ck_audit_trace_events_event_type`` gains ``turn_resumed`` (the first row of
  a resumed turn's own audit id).

Downgrade: drops the column (the stored sets are lost); restores the trace
CHECK ``NOT VALID`` (``audit_trace_events`` is append-only - the 0115 / 0125 /
0128 / 0136 / 0138 / 0151 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0152"
down_revision = "0151"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Frozen as literals (0151's set), never imported from ``TraceEventType``.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("turn_resumed",)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.add_column("messages", sa.Column("resume_state", sa.LargeBinary(), nullable=True))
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
    op.drop_column("messages", "resume_state")
