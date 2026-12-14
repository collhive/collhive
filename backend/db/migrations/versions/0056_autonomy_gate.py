"""Autonomy-ceiling gate: audit linkage + trace event type.

Revision ID: 0056
Revises: 0055
Create Date: 2026-07-02

Changes:
  1. Adds nullable ``automation_id`` (UUID FK → ``automations.id``, ON DELETE SET NULL)
     to ``audit_tool_calls`` so automation runs are traceable in the audit log.
     An index is created on the column for lookup performance.

  2. Extends the ``ck_audit_trace_events_event_type`` CHECK constraint on
     ``audit_trace_events`` to include the new ``autonomy_denied`` value, emitted
     by the pre-dispatch gate in ``backend/agents/groups/base.py`` when an
     automation's ``read_only`` ceiling blocks a mutating (or unclassified) skill.

Reversible: downgrade removes the FK column, index, and reverts the CHECK.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None

# ---------------------------------------------------------------------------
# audit_trace_events — event_type CHECK
# ---------------------------------------------------------------------------

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Full set of values after 0052 (which added policy_blocked).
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
    "policy_blocked",
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("autonomy_denied",)

# ---------------------------------------------------------------------------
# audit_tool_calls — automation_id FK column
# ---------------------------------------------------------------------------

_AUDIT_TABLE = "audit_tool_calls"
_AUDIT_FK_COL = "automation_id"
_AUDIT_FK_NAME = "fk_audit_tool_calls_automation_id"
_AUDIT_IDX_NAME = "ix_audit_tool_calls_automation_id"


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
    # 1. Add automation_id FK column to audit_tool_calls.
    op.add_column(
        _AUDIT_TABLE,
        sa.Column(
            _AUDIT_FK_COL,
            UUID(as_uuid=True),
            sa.ForeignKey("automations.id", ondelete="SET NULL", name=_AUDIT_FK_NAME),
            nullable=True,
        ),
    )
    op.create_index(_AUDIT_IDX_NAME, _AUDIT_TABLE, [_AUDIT_FK_COL])

    # 2. Extend trace event type CHECK to include autonomy_denied.
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_NEW_VALUES)})"
    )


def downgrade() -> None:
    # 2. Revert trace event type CHECK.
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_OLD_VALUES)})"
    )

    # 1. Drop automation_id column (index first, then column+FK).
    op.drop_index(_AUDIT_IDX_NAME, table_name=_AUDIT_TABLE)
    op.drop_column(_AUDIT_TABLE, _AUDIT_FK_COL)
