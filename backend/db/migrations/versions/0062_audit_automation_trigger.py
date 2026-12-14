"""Add automation_trigger column to audit_tool_calls ("Run now").

Revision ID: 0062
Revises: 0061
Create Date: 2026-07-14

Changes:
  Adds ``audit_tool_calls.automation_trigger TEXT NULL`` with a closed-set
  CHECK (mirrors ``AutomationTrigger`` in backend/db/constants.py):

    NULL        — not an automation-triggered turn (automation_id is also NULL).
    'scheduled' — the scheduler claimed the automation because it was due.
    'manual'    — a user clicked "Run now" (POST /api/automations/{id}/run).

  Distinguishes a manual "Run now" click from a scheduled tick within the
  audit trail, cheaply — a plain nullable column, no new table.  Unlike
  ``dispatch_via`` (transport of a tool call — local relay vs backend), this
  column is about *why the run happened*, so it is kept separate rather than
  overloading dispatch_via's existing meaning.
"""

import sqlalchemy as sa
from alembic import op

revision = "0062"
down_revision = "0061"
branch_labels = None
depends_on = None

_TABLE = "audit_tool_calls"
_COLUMN = "automation_trigger"
_CHECK = "ck_audit_tool_calls_automation_trigger"
_VALUES = ("scheduled", "manual")


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column(_COLUMN, sa.Text(), nullable=True))
    values = ", ".join(f"'{v}'" for v in _VALUES)
    op.create_check_constraint(_CHECK, _TABLE, f"{_COLUMN} IS NULL OR {_COLUMN} IN ({values})")


def downgrade() -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, _COLUMN)
