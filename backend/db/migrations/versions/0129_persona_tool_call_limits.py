"""Per-persona tool-call limits + the tool_limit_paused trace event.

Revision ID: 0129
Revises: 0128
Create Date: 2026-10-08

the global cap on tool calls per turn (``MAX_TOOL_CALLS_PER_TURN``
= 5) becomes two per-persona limits, set in the persona's Models panel:

- ``personas.tool_call_hard_limit`` INT NOT NULL DEFAULT 10, CHECK 1..50
  (``TOOL_CALL_HARD_LIMIT_MAX``) — the loop stops there and the answer is
  summarised from what was gathered (as at the old cap);
- ``personas.tool_call_soft_limit`` INT NULL, CHECK ``soft IS NULL OR
  (soft >= 1 AND soft < hard)`` — NULL = never ask; otherwise the loop
  pauses once per answer, before the call beyond it, and asks the employee
  whether to continue.

Every existing persona gets hard = 10 (the column default), soft = NULL.

Extends ONE closed set: ``ck_audit_trace_events_event_type`` (mirrors
``TraceEventType``) — 0128's set plus ``tool_limit_paused`` (the pause's
outcome row).

Downgrade: drops both columns (their CHECKs go with them). The trace CHECK
is restored ``NOT VALID`` — ``audit_trace_events`` is append-only, so a
``tool_limit_paused`` row written meanwhile stays (the 0115 / 0119 / 0121 /
0122 / 0125 / 0128 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0129"
down_revision = "0128"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Frozen as literals (never imported from backend.constants): a migration
# states the schema as it was decided, whatever the constant later becomes.
_DEFAULT_HARD_LIMIT = 10
_HARD_LIMIT_MAX = 50

# Frozen as literals (the 0128 set), never imported from ``TraceEventType``.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("tool_limit_paused",)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.add_column(
        "personas",
        sa.Column(
            "tool_call_hard_limit",
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_DEFAULT_HARD_LIMIT)),
        ),
    )
    op.add_column("personas", sa.Column("tool_call_soft_limit", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_personas_tool_call_hard_limit",
        "personas",
        f"tool_call_hard_limit BETWEEN 1 AND {_HARD_LIMIT_MAX}",
    )
    op.create_check_constraint(
        "ck_personas_tool_call_soft_limit",
        "personas",
        "tool_call_soft_limit IS NULL OR "
        "(tool_call_soft_limit >= 1 AND tool_call_soft_limit < tool_call_hard_limit)",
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

    op.drop_constraint("ck_personas_tool_call_soft_limit", "personas", type_="check")
    op.drop_constraint("ck_personas_tool_call_hard_limit", "personas", type_="check")
    op.drop_column("personas", "tool_call_soft_limit")
    op.drop_column("personas", "tool_call_hard_limit")
