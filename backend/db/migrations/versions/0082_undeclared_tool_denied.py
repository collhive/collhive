"""Add undeclared_tool_denied to the trace-event and audit-step CHECK sets.

Revision ID: 0082
Revises: 0081
Create Date: 2026-08-27

This wires ``backend/agents/groups/base.py``'s per-call safety
chokepoint to assert, on EVERY dispatch, that the ``(mcp_server_id,
mcp_tool)`` pair about to be called is in the skill's declared tool set
(``skill_tools``, or the legacy single ``skills.mcp_server_id``/``mcp_tool``
binding for a skill with no declared rows). A denial here follows the exact
shape of its siblings ``rbac_denied`` / ``autonomy_denied``: a distinct
trace event, a distinct ``audit_tool_call_steps`` status, and the dispatch
never happens.

Extends TWO closed sets, both DB CHECK constraints, with the SAME new value:
  - ``ck_audit_trace_events_event_type`` on ``audit_trace_events`` (mirrors
    ``TraceEventType`` in ``backend/db/constants.py``)
  - ``ck_audit_tool_call_steps_status`` on ``audit_tool_call_steps`` (mirrors
    ``AuditStepStatus``)

Follows the established extend-a-CHECK pattern (0056, 0060, 0074): DROP +
re-ADD CONSTRAINT with the widened value list.

Downgrade: Postgres DOES re-validate
a CHECK constraint against every existing row when you ``ADD CONSTRAINT``
without ``NOT VALID``. So if any ``undeclared_tool_denied`` row has been written
(trace event or step), ``downgrade()`` will fail with a
``CheckViolationError`` and roll back cleanly — it does NOT silently
succeed while leaving stale rows behind.

This is deliberately left as a hard failure rather than "fixed" to
downgrade cleanly. ``audit_trace_events``/``audit_tool_call_steps`` are
APPEND-ONLY audit tables (see ``ARCHITECTURE.md``'s security invariants) —
a downgrade that silently deleted or rewrote existing ``undeclared_tool_denied``
rows to make the old, narrower CHECK pass would corrupt audit history to
serve a schema rollback, which is worse than the rollback simply not being
available. If an operator genuinely needs to downgrade past this migration
on a database that has such rows, that requires a manual, reviewed decision
about what happens to those specific rows (e.g. export them for compliance
retention before removal) — never something this migration does on its own.

Backend-only: no new table, no Pydantic schema change, no codegen impact —
neither ``TraceEventType`` nor ``AuditStepStatus`` is exposed through any
admin API response model today.
"""

from alembic import op

revision = "0082"
down_revision = "0081"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Full set of values after 0074 (which added admin_confirm).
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("undeclared_tool_denied",)

_STEP_TABLE = "audit_tool_call_steps"
_STEP_CONSTRAINT = "ck_audit_tool_call_steps_status"

# Full set of values since 0059 (table creation) — unchanged until now.
_STEP_OLD_VALUES = (
    "success",
    "rbac_denied",
    "autonomy_denied",
    "error",
)
_STEP_NEW_VALUES = _STEP_OLD_VALUES + ("undeclared_tool_denied",)


def _in_expr(column: str, values: tuple) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_NEW_VALUES)})"
    )
    op.execute(f'ALTER TABLE "{_STEP_TABLE}" DROP CONSTRAINT "{_STEP_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_STEP_TABLE}" ADD CONSTRAINT "{_STEP_CONSTRAINT}" '
        f"CHECK ({_in_expr('status', _STEP_NEW_VALUES)})"
    )


def downgrade() -> None:
    op.execute(f'ALTER TABLE "{_STEP_TABLE}" DROP CONSTRAINT "{_STEP_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_STEP_TABLE}" ADD CONSTRAINT "{_STEP_CONSTRAINT}" '
        f"CHECK ({_in_expr('status', _STEP_OLD_VALUES)})"
    )
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_OLD_VALUES)})"
    )
