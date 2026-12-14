"""Add skill_unavailable to audit_trace_events + audit_tool_calls CHECKs.

Revision ID: 0088
Revises: 0087
Create Date: 2026-09-03

Renumbered from 0087 to 0088: three
branches independently claimed 0087 (revising 0086) — the persona-invariant
migration, this one, and the conversation-personas one. Decided ordering:
``0087_persona_group_invariant_and_grant_actions`` keeps 0087 and merges
first; this migration becomes 0088, revising 0087; the conversation-personas
migration becomes 0089. 0087 touches unrelated constraints (``ck_audit_admin_actions_action_type`` +
a persona backfill) — no content conflict, only a numbering collision.

A pinned ``library_skill`` ai_step could dispatch a skill sitting in a
*disabled* skill group, or a skill that is itself disabled, even though
neither is ever reachable via chat — ``Supervisor.run`` only ever routes to
``enabled_skill_groups`` and ``GroupSubagent._load`` only ever registers
``enabled_skills_for_group``. This is the ``enabled``-axis twin of the
group-grant asymmetry ``RBACDeniedError``'s gate and
migration 0052's ``policy_blocked`` value closed on the RBAC/policy axes —
the governing principle, verbatim (maintainer): **an automation can never
reach a capability the user couldn't reach themselves in chat, and may
reach less.**

``run_library_skill_step`` (``backend/automations/ai_step_dispatch.py``) now
raises a dedicated ``SkillUnavailableError`` (``backend/agents/exceptions.py``)
before any model is resolved when the pinned skill's group is disabled or
the skill itself is disabled. Deliberately a NEW status/event value, not a
reuse of ``rbac_denied``: this is a configuration/availability denial (fires
for every role, not a specific one's grants) — distinct from an access-
control denial, so an admin reading Audit Logs can tell "grant this role
access" apart from "re-enable this skill/group".

Extends TWO closed sets, both DB CHECK constraints, with the SAME new value
(``skill_unavailable``), mirroring 0052's exact shape (turn-level, not
per-call — this fires before ``GroupSubagent`` is ever constructed, so it
belongs on ``audit_tool_calls``, not ``audit_tool_call_steps``, unlike
0082's ``undeclared_tool_denied``, which is a per-call denial):
  - ``ck_audit_trace_events_event_type`` on ``audit_trace_events`` (mirrors
    ``TraceEventType`` in ``backend/db/constants.py``)
  - ``ck_audit_tool_calls_status`` on ``audit_tool_calls`` (mirrors
    ``AuditStatus``)

Follows the established extend-a-CHECK pattern (0052, 0056, 0060, 0074,
0082): DROP + re-ADD CONSTRAINT with the widened value list. Reversible
under the same caveat 0082 documents: Postgres re-validates a CHECK against
every existing row on ``ADD CONSTRAINT`` (no ``NOT VALID`` here either), so
``downgrade()`` will fail loudly with a ``CheckViolationError`` — not
silently succeed while corrupting history — if any ``skill_unavailable`` row
has been written. ``audit_trace_events``/``audit_tool_calls`` are
APPEND-ONLY audit tables; this migration never rewrites or deletes existing
rows to force a clean rollback.

Backend-only: no new table, no Pydantic schema change, no codegen impact —
neither ``TraceEventType`` nor ``AuditStatus`` is exposed through any admin
API response model today.
"""

from alembic import op

revision = "0088"
down_revision = "0087"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Full set of values after 0082 (which added undeclared_tool_denied) — the
# last migration to touch this constraint.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("skill_unavailable",)

_AUDIT_TABLE = "audit_tool_calls"
_AUDIT_CONSTRAINT = "ck_audit_tool_calls_status"

# Full set of values after 0052 (which added policy_blocked) — the last
# migration to touch this constraint.
_AUDIT_OLD_VALUES = (
    "success",
    "rbac_denied",
    "clarification_requested",
    "policy_blocked",
    "error",
)
_AUDIT_NEW_VALUES = _AUDIT_OLD_VALUES + ("skill_unavailable",)


def _in_expr(column: str, values: tuple) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_NEW_VALUES)})"
    )

    op.execute(f'ALTER TABLE "{_AUDIT_TABLE}" DROP CONSTRAINT "{_AUDIT_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_AUDIT_TABLE}" ADD CONSTRAINT "{_AUDIT_CONSTRAINT}" '
        f"CHECK ({_in_expr('status', _AUDIT_NEW_VALUES)})"
    )


def downgrade() -> None:
    op.execute(f'ALTER TABLE "{_AUDIT_TABLE}" DROP CONSTRAINT "{_AUDIT_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_AUDIT_TABLE}" ADD CONSTRAINT "{_AUDIT_CONSTRAINT}" '
        f"CHECK ({_in_expr('status', _AUDIT_OLD_VALUES)})"
    )

    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_OLD_VALUES)})"
    )
