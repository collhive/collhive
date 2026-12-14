"""Add llm_step_models to the audit_trace_events CHECK.

Revision ID: 0128
Revises: 0127
Create Date: 2026-10-07

Detailed view names the model behind every step. Each agent
step and purpose (routing, the guard, a persona's run or a consult, a
step-limit summary, a title, the Admin Assistant's loop, a skill description,
wrapper discovery) writes ONE ``llm_step_models`` trace row when it ends,
naming every model it called, in order, with its role (primary / backup N /
via chain) and its token usage. A new type rather than a field on an existing
row: no existing row is written once per step, and a successful call wrote no
row at all before.

Extends ONE closed set: ``ck_audit_trace_events_event_type`` (mirrors
``TraceEventType``) — 0125's set plus the new value.

Downgrade: ``audit_trace_events`` is append-only; the CHECK is restored
``NOT VALID`` (the 0115 / 0119 / 0121 / 0122 / 0125 precedent).
"""

from __future__ import annotations

from alembic import op

revision = "0128"
down_revision = "0127"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Frozen as literals (the 0125 set), never imported from ``TraceEventType``.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("llm_step_models",)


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
