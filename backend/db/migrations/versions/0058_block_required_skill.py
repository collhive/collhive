"""Add required_skill_id to automation_blocks (RBAC-filtered block visibility).

Revision ID: 0058
Revises: 0057
Create Date: 2026-07-11

Changes:
  Adds ``required_skill_id UUID NULL`` to ``automation_blocks`` with a foreign
  key to ``skills.id`` ON DELETE SET NULL.

  A NULL value (the default) means "always visible" — all authenticated users
  see the block in the picker (current v1 behaviour).  A non-NULL value means
  the block is only shown to users whose role passes check_skill_access for
  that skill; the runtime RBAC + autonomy ceiling still apply independently.

Reversible: downgrade drops the column (and its FK constraint).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None

_TABLE = "automation_blocks"
_COLUMN = "required_skill_id"
_FK_NAME = "fk_automation_blocks_required_skill_id"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(
            _COLUMN,
            UUID(as_uuid=True),
            sa.ForeignKey("skills.id", ondelete="SET NULL", name=_FK_NAME),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_constraint(_FK_NAME, _TABLE, type_="foreignkey")
    op.drop_column(_TABLE, _COLUMN)
