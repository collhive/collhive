"""Add tool_call_deduplicated to the audit_trace_events CHECK.

Revision ID: 0119
Revises: 0118
Create Date: 2026-10-06

the repeat-call guard: within one ``PersonaSubagent`` run, a
tool call identical to an earlier successful one (same MCP server and tool,
same arguments after normalisation) is not dispatched. The 2nd is replayed
to the model (a read tool) or refused (a write tool); the 3rd ends the loop
with a tools-free answer. Each caught repeat is recorded as one
``tool_call_deduplicated`` trace row ``{persona_name, mcp_server, mcp_tool,
repeat, mutating, action}``.

Extends ONE closed set: ``ck_audit_trace_events_event_type`` (mirrors
``TraceEventType`` in ``backend/db/constants.py``).
``audit_tool_call_steps.status`` is deliberately not extended: a caught
repeat's step row is recorded as ``error`` (nothing was dispatched), the
0091 precedent for a refusal; the trace row's ``action`` keeps the
distinction.

Downgrade: ``audit_trace_events`` is append-only, so a
``tool_call_deduplicated`` row written while 0119 was applied can never be
removed. The CHECK is restored ``NOT VALID`` (the 0115 precedent): existing
rows stay, only new ones are checked.
"""

from __future__ import annotations

from alembic import op

revision = "0119"
down_revision = "0118"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Frozen as literals (the 0115 set — nothing between 0115 and 0118 changed
# it), never imported from ``TraceEventType``: a later change to the enum
# must arrive through its own migration.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("tool_call_deduplicated",)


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
