"""A failed turn's error code, phase and exception type on its audit row.

Revision ID: 0199
Revises: 0198
Create Date: 2026-11-25

Decision 2026-11-25: ``audit_tool_calls`` gains three nullable columns, written
in the INSERT (the table is append-only, so a column is never updated):

* ``error_code`` TEXT - the code the ``turn_error`` trace row and the ``error`` frame carry
  (``tool_error``, ``internal_error``, ``llm_transient`` ...). Free text: the set lives in
  code, like the trace row's.
* ``error_phase`` TEXT, CHECK ``routing | model | tool | answer | other``.
* ``error_type`` TEXT - the exception's class name, e.g. ``McpCallError``.

The exception TEXT is deliberately not stored (it can hold user data or a tool's echo of a
credential); it stays in the log. No backfill: an old row keeps NULLs.

Downgrade drops the CHECK and the three columns.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0199"
down_revision = "0198"
branch_labels = None
depends_on = None

_TABLE = "audit_tool_calls"
_COLUMNS = ("error_code", "error_phase", "error_type")
_CHECK = "ck_audit_tool_calls_error_phase"
# Frozen as literals, never imported from ``AuditErrorPhase``: a later change to the
# enum must arrive through its own migration.
_PHASES = ("routing", "model", "tool", "answer", "other")


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column(_TABLE, sa.Column(name, sa.Text(), nullable=True))
    values = ", ".join(f"'{v}'" for v in _PHASES)
    op.create_check_constraint(_CHECK, _TABLE, f"error_phase IS NULL OR error_phase IN ({values})")


def downgrade() -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    for name in reversed(_COLUMNS):
        op.drop_column(_TABLE, name)
