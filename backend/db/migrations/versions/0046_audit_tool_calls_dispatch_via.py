"""Add dispatch_via column to audit_tool_calls for relay-dispatch marking.

Revision ID: 0046
Revises: 0045
Create Date: 2026-06-19

Changes:
  Adds ``audit_tool_calls.dispatch_via TEXT NULL``.

  NULL  → normal backend-executed call (native MCP or wrapper).
  'local_relay' → tool was dispatched via the Electron local-MCP relay;
                  result is client-reported (trust-boundary noted in ARCHITECTURE.md).

  Deliberately kept as free-text rather than a CHECK-constrained enum so future
  relay variants (e.g. 'remote_relay') can be added without a schema migration.
"""

import sqlalchemy as sa
from alembic import op

revision = "0046"
down_revision = "0045"
branch_labels = None
depends_on = None

_TABLE = "audit_tool_calls"
_COLUMN = "dispatch_via"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column(_TABLE, _COLUMN)
