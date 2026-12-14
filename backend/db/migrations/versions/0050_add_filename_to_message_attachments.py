"""Add filename column to message_attachments for document display.

Revision ID: 0050
Revises: 0049
Create Date: 2026-06-26

Changes:
  Adds nullable ``filename TEXT`` column to ``message_attachments``.

  Documents (pdf, csv, docx, etc.) store their original filename here so
  the client can display it in the compose area, bubble, and on history
  reload.  Images do not use this column (it remains NULL for them) — the
  design stores the column here rather than on a separate table so the
  document + image paths share the same attachment substrate without a schema
  fork.

  The column is nullable and has no default so the migration is non-blocking
  (existing image rows simply carry NULL).  Reversible: downgrade drops the
  column.
"""

import sqlalchemy as sa
from alembic import op

revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None

_TABLE = "message_attachments"
_COLUMN = "filename"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column(_TABLE, _COLUMN)
