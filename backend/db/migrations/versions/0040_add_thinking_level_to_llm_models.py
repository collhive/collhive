"""Add thinking_level column to llm_models.

Stores the per-model thinking/effort level that is passed to pydantic-ai's
model-level settings on construction.  NULL = provider default (current
behaviour unchanged).  Non-NULL values are: off, minimal, low, medium, high,
xhigh.

Revision ID: 0040
Revises: 0039
Create Date: 2026-06-10

"""

import sqlalchemy as sa
from alembic import op

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None

_CONSTRAINT = "ck_llm_models_thinking_level"
_TABLE = "llm_models"
_VALUES = ("off", "minimal", "low", "medium", "high", "xhigh")


def _check_expr() -> str:
    csv = ", ".join(f"'{v}'" for v in _VALUES)
    return f"thinking_level IN ({csv})"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("thinking_level", sa.Text, nullable=True))
    op.execute(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_CONSTRAINT} CHECK ({_check_expr()})")


def downgrade() -> None:
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_CONSTRAINT}")
    op.drop_column(_TABLE, "thinking_level")
