"""Add llm_stream_regenerated to the audit_trace_events CHECK.

Revision ID: 0122
Revises: 0121
Create Date: 2026-10-06

a chat turn's final answer that fails AFTER text reached the
client is regenerated once, tools-free, after a ``stream_reset`` frame tells
the client to discard the partial text. The regeneration is recorded as one
``llm_stream_regenerated`` trace row ``{reason, model, from_model, to_model,
status_code, error}``, so it shows in the audit trail and in Detailed view.
A new type rather than ``llm_fallback`` with a flag: the regeneration may
run on the SAME model (no backup), and ``llm_fallback`` also drives the
always-sent ``recovery`` frame's "switched to the backup model" line.

Extends ONE closed set: ``ck_audit_trace_events_event_type`` (mirrors
``TraceEventType`` in ``backend/db/constants.py``) — 0121's set plus the new
value.

Downgrade: ``audit_trace_events`` is append-only, so an
``llm_stream_regenerated`` row written while 0122 was applied can never be
removed. The CHECK is restored ``NOT VALID`` (the 0115 / 0119 / 0121
precedent): existing rows stay, only new ones are checked.
"""

from __future__ import annotations

from alembic import op

revision = "0122"
down_revision = "0121"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Frozen as literals (the 0121 set), never imported from ``TraceEventType``:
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
    "turn_error",
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("llm_stream_regenerated",)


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
