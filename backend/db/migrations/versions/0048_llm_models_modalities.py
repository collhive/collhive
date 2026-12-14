"""Add modalities column to llm_models.

Revision ID: 0048
Revises: 0047
Create Date: 2026-06-24

Changes:
  ``llm_models.modalities TEXT[] NOT NULL DEFAULT '{}'::text[]``

  A CHECK constraint ``ck_llm_models_modalities`` enforces that every element
  is one of 'image', 'document', 'audio', 'video'.  The constraint uses the
  PostgreSQL array containment operator ``<@`` so it works for any subset
  (including the empty array default).

  Existing rows default to an empty array (no modality claims).
"""

import sqlalchemy as sa
from alembic import op

revision = "0048"
down_revision = "0047"
branch_labels = None
depends_on = None

_TABLE = "llm_models"
_COLUMN = "modalities"
_CONSTRAINT = "ck_llm_models_modalities"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(
            _COLUMN,
            sa.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
    )
    op.create_check_constraint(
        _CONSTRAINT,
        _TABLE,
        "modalities <@ '{image,document,audio,video}'::text[]",
    )


def downgrade() -> None:
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.drop_column(_TABLE, _COLUMN)
