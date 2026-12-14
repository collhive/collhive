"""Dedicated admin-confirm TraceEventType.

Revision ID: 0074
Revises: 0073
Create Date: 2026-08-04

Extends the ``ck_audit_trace_events_event_type`` CHECK constraint on
``audit_trace_events`` to add ``admin_confirm`` — emitted by
``backend.admin_agent.tools.wrapper.run_admin_tool`` at the confirm gate for a
mutating Admin Control tool call, replacing the interim reuse of
``autonomy_denied`` for this purpose (a placeholder).

Covers three payload shapes, all sharing this one event type (distinguished
by payload fields, no further CHECK needed — payload is JSONB):
  - No ``confirm_cb`` available (non-WS caller): ``status=confirm_required``,
    the tool is NOT executed.
  - A ``confirm_cb`` is available and the admin approved: ``status=approved``,
    ``approved=true`` — the tool then executes and separately emits its own
    ``tool_result``/``error`` event, same as any other call.
  - A ``confirm_cb`` is available and the admin declined (or the confirm
    request timed out, treated identically): ``status=declined``,
    ``approved=false`` — the tool is NOT executed.

Backend-only: no other schema change.

Reversible in the empty-table case: downgrade reverts the CHECK to its
pre-0074 value set. Postgres DOES re-validate a CHECK constraint
against every existing row when you ``ADD CONSTRAINT`` without
``NOT VALID`` — it is NOT true that only new writes are affected. So if any
``admin_confirm`` row has been written, ``downgrade()`` will fail with a
``CheckViolationError`` rather than silently succeeding. This is the
correct behaviour, not a bug: ``audit_trace_events`` is an APPEND-ONLY audit
table, and a downgrade that silently deleted or rewrote existing
``admin_confirm`` rows to force the old CHECK to pass would corrupt audit
history to serve a schema rollback. An operator who needs to downgrade past
this migration on a database with such rows must make a manual, reviewed
decision about those specific rows — never something the migration does on
its own.
"""

from alembic import op

revision = "0074"
down_revision = "0073"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Full set of values after 0060 (which added step_limit_reached).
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("admin_confirm",)


def _in_expr(column: str, values: tuple) -> str:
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
        f"CHECK ({_in_expr('event_type', _TRACE_OLD_VALUES)})"
    )
