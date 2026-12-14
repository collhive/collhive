"""Add persona_consulted to the audit_trace_events CHECK.

Revision ID: 0091
Revises: 0090
Create Date: 2026-09-03

Revises 0090_blueprint_instances.py. The two migrations are independent:
0090 changes the `automations`/blueprint schema; this one touches only
`audit_trace_events`.

`consult_persona` (invariants I1-I7) is a first-party tool
registered in the employee tool loop (`backend/agents/groups/base.py`) that
lets a persona hand off a question to another persona the INVOKING USER can
reach, through the SAME per-call chokepoint that already enforces RBAC
(`check_group_access`) and the automation autonomy ceiling for every skill
call. Each attempt is recorded twice on `audit_trace_events` — once
`status="started"` before the nested run, once at the end with the outcome
(`success` / `rbac_denied` / `error` / `limit`) — see
`backend/api/schemas/trace_payloads.py::PersonaConsultedPayload`.

Extends ONE closed set (unlike 0082/0088, which extended a matching pair):
  - `ck_audit_trace_events_event_type` on `audit_trace_events` (mirrors
    `TraceEventType` in `backend/db/constants.py`)

`audit_tool_call_steps.status` (`ck_audit_tool_call_steps_status`) is
DELIBERATELY NOT extended — a consult attempt's step row reuses the
existing `success` / `rbac_denied` / `error` values (a budget/handoff-limit
refusal is recorded as `error`; the trace event's own `status="limit"` is
where that distinction is preserved for anyone reading the finer-grained
trace stream instead of the audit-step summary).

Follows the established extend-a-CHECK pattern (0052, 0056, 0060, 0074,
0082, 0088): DROP + re-ADD CONSTRAINT with the widened value list.
Reversible under the same caveat those migrations document: Postgres
re-validates a CHECK against every existing row on `ADD CONSTRAINT` (no
`NOT VALID` here either), so `downgrade()` will fail loudly with a
`CheckViolationError` — not silently succeed while corrupting history — if
any `persona_consulted` row has been written. `audit_trace_events` is an
APPEND-ONLY audit table; this migration never rewrites or deletes existing
rows to force a clean rollback.

Backend-only: no new table, no Pydantic schema change to any DB-backed
model, no codegen impact from the migration itself — `PersonaConsultedPayload`
is a WS/trace-stream-only type (injected into openapi.json directly by
`backend/export_openapi.py`, same as its siblings), not a route response
model.
"""

from alembic import op

revision = "0091"
down_revision = "0090"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Full set of values after 0088 (which added skill_unavailable) — the last
# migration to touch this constraint (0089 does not).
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("persona_consulted",)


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
