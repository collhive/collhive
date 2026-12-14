"""Add automations.last_error for error-visibility (Part B).

Revision ID: 0064
Revises: 0063
Create Date: 2026-07-23

Adds a nullable ``automations.last_error TEXT`` column. The runner
(``backend/automations/runner.py``) sets it at the same points it sets
``status='error'`` / ``'paused_reconsent'``:

  - Known branches (clarification, policy-block, autonomy-ceiling, OAuth
    consent) reuse the SAME friendly templated string already composed and
    delivered to the owner via ``_deliver_message`` — no new copy.
  - The generic ``except Exception`` / ``LLMTransientError`` branches set a
    NEW sanitized generic string (the real exception stays in the logs only
    — never persisted here, per the two-tier error discipline).

Cleared (set NULL) whenever the automation returns to ``status='active'``
(a successful run, or the new ``POST /api/automations/{id}/resume``).

Reversible: downgrade drops the column.
"""

import sqlalchemy as sa
from alembic import op

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None

_TABLE = "automations"
_COL = "last_error"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(_COL, sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column(_TABLE, _COL)
