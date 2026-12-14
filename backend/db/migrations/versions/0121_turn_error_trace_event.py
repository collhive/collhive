"""Add turn_error to the audit_trace_events CHECK.

Revision ID: 0121
Revises: 0120
Create Date: 2026-10-06

↻ Retry on a reloaded chat prompt is the server's decision
(``retry_eligibility``), and a retry cannot fix every failure: an input,
access or configuration error stays non-retryable. The error code is only
on the live ``error`` frame, so the chat turn now records it with the
attempt as one ``turn_error`` trace row ``{code}`` (plus ``skill_id`` when
the turn invoked a skill), read back through ``ERROR_CODE_RETRYABLE``.

Extends ONE closed set: ``ck_audit_trace_events_event_type`` (mirrors
``TraceEventType`` in ``backend/db/constants.py``). 0120 changed only the
admin-action set, so the trace set here is 0119's.

Downgrade: ``audit_trace_events`` is append-only, so a ``turn_error`` row
written while 0121 was applied can never be removed. The CHECK is restored
``NOT VALID`` (the 0115 / 0119 precedent): existing rows stay, only new
ones are checked.
"""

from __future__ import annotations

from alembic import op

revision = "0121"
down_revision = "0120"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Frozen as literals (the 0119 set), never imported from ``TraceEventType``:
# a later change to the enum must arrive through its own migration.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("turn_error",)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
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
