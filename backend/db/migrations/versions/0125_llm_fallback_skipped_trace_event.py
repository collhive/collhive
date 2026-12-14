"""Add llm_fallback_skipped to the audit_trace_events CHECK.

Revision ID: 0125
Revises: 0124
Create Date: 2026-10-06

the fallback engine walks a model setting's EXPANDED
backup list. A backup it does not call (its model or provider is
disabled, it cannot be built, or it cannot read the turn's attachments) is
recorded as one ``llm_fallback_skipped`` trace row ``{model, reason,
via_chain}``. A new type rather than ``llm_fallback`` with a flag:
``llm_fallback`` drives the always-sent ``recovery`` frame's "switched to the
backup model" line, and a skip switches nothing.

Extends ONE closed set: ``ck_audit_trace_events_event_type`` (mirrors
``TraceEventType``) — 0122's set plus the new value.

Downgrade: ``audit_trace_events`` is append-only; the CHECK is restored
``NOT VALID`` (the 0115 / 0119 / 0121 / 0122 precedent).
"""

from __future__ import annotations

from alembic import op

revision = "0125"
down_revision = "0124"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Frozen as literals (the 0122 set), never imported from ``TraceEventType``.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("llm_fallback_skipped",)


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
