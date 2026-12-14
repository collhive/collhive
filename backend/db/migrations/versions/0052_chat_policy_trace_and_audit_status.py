"""Add policy_blocked to audit_trace_events CHECK + audit_tool_calls status CHECK.

Revision ID: 0052
Revises: 0051
Create Date: 2026-06-29

Changes:
  1. Extends ``audit_trace_events.event_type`` CHECK constraint to include the
     new ``policy_blocked`` value, emitted by the chat-policy guard when
     the guard model returns ``allowed=false``.

  2. Extends ``audit_tool_calls.status`` CHECK constraint to include
     ``policy_blocked``, so blocked turns can be written with a distinct audit
     status rather than reusing an existing value.

Both changes are reversible: downgrade drops the new value from each constraint.
"""

from alembic import op

revision = "0052"
down_revision = "0051"
branch_labels = None
depends_on = None

# ---------------------------------------------------------------------------
# audit_trace_events — event_type CHECK
# ---------------------------------------------------------------------------

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Full set of values as they exist after migration 0044 renamed the constraint.
# (0036 was the last migration to add a value — output_validation_retry.)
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
    "output_validation_retry",
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("policy_blocked",)

# ---------------------------------------------------------------------------
# audit_tool_calls — status CHECK
# ---------------------------------------------------------------------------

_AUDIT_TABLE = "audit_tool_calls"
_AUDIT_CONSTRAINT = "ck_audit_tool_calls_status"

_AUDIT_OLD_VALUES = (
    "success",
    "rbac_denied",
    "clarification_requested",
    "error",
)
_AUDIT_NEW_VALUES = _AUDIT_OLD_VALUES + ("policy_blocked",)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _in_expr(column: str, values: tuple) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


# ---------------------------------------------------------------------------
# Upgrade / downgrade
# ---------------------------------------------------------------------------


def upgrade() -> None:
    # 1. Extend trace event type CHECK.
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_NEW_VALUES)})"
    )

    # 2. Extend audit status CHECK.
    op.execute(f'ALTER TABLE "{_AUDIT_TABLE}" DROP CONSTRAINT "{_AUDIT_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_AUDIT_TABLE}" ADD CONSTRAINT "{_AUDIT_CONSTRAINT}" '
        f"CHECK ({_in_expr('status', _AUDIT_NEW_VALUES)})"
    )


def downgrade() -> None:
    # 2. Revert audit status CHECK.
    op.execute(f'ALTER TABLE "{_AUDIT_TABLE}" DROP CONSTRAINT "{_AUDIT_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_AUDIT_TABLE}" ADD CONSTRAINT "{_AUDIT_CONSTRAINT}" '
        f"CHECK ({_in_expr('status', _AUDIT_OLD_VALUES)})"
    )

    # 1. Revert trace event type CHECK.
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_OLD_VALUES)})"
    )
