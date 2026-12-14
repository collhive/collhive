"""Persona-direct tool calls: tool_selected trace event, step skill_name nullable.

Revision ID: 0115
Revises: 0114
Create Date: 2026-10-02

a turn goes to the persona, whose subagent
calls the tools the persona attaches (``persona_servers``) with no skill
involved. Two schema changes record such a call honestly:

  - ``ck_audit_trace_events_event_type`` gains ``tool_selected`` — emitted
    after the access check (``check_tool_access``) allows a persona-direct
    call, the twin of ``skill_selected`` for a skill run.
  - ``audit_tool_call_steps.skill_name`` becomes NULLable — a persona-direct
    call's step row has no skill. ``audit_tool_calls.skill_name`` is already
    nullable (the turn-level row) and is untouched.

Downgrade: both tables are append-only, so a ``tool_selected`` trace row or a
NULL ``skill_name`` step row written while 0115 was applied can never be
removed. The trace CHECK is restored ``NOT VALID`` and ``skill_name``'s NOT
NULL is restored as a ``NOT VALID`` CHECK (``ck_audit_tool_call_steps_
skill_name_not_null``) rather than ``SET NOT NULL`` (which always validates
every row): existing rows stay, only new ones are checked (the 0114
precedent).
"""

from __future__ import annotations

from alembic import op

revision = "0115"
down_revision = "0114"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"
_STEPS_TABLE = "audit_tool_call_steps"
_STEPS_NOT_NULL = "ck_audit_tool_call_steps_skill_name_not_null"

# Frozen as literals (the 0091 set — nothing between 0091 and 0114 changed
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("tool_selected",)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_NEW_VALUES)})"
    )
    op.execute(f'ALTER TABLE "{_STEPS_TABLE}" DROP CONSTRAINT IF EXISTS "{_STEPS_NOT_NULL}"')
    op.execute(f'ALTER TABLE "{_STEPS_TABLE}" ALTER COLUMN skill_name DROP NOT NULL')


def downgrade() -> None:
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_OLD_VALUES)}) NOT VALID"
    )
    op.execute(
        f'ALTER TABLE "{_STEPS_TABLE}" ADD CONSTRAINT "{_STEPS_NOT_NULL}" '
        "CHECK (skill_name IS NOT NULL) NOT VALID"
    )
