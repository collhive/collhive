"""Per-model optional max output tokens.

Revision ID: 0148
Revises: 0147
Create Date: 2026-10-21

``llm_models.max_output_tokens`` INT NULL, CHECK NULL or 1..1_000_000
(``ck_llm_models_max_output_tokens``): sent as pydantic-ai's ``max_tokens`` on
every call to the model. NULL (every existing row) = send none, today's
behaviour. The bounds are ``backend.constants.MAX_OUTPUT_TOKENS_MIN`` / ``_MAX``
(copied here so the migration never changes with the constants).

Downgrade: drops the CHECK and the column; a stored cap is lost.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0148"
down_revision = "0147"
branch_labels = None
depends_on = None

_TABLE = "llm_models"
_MIN = 1
_MAX = 1_000_000


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("max_output_tokens", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_llm_models_max_output_tokens",
        _TABLE,
        f"max_output_tokens IS NULL OR max_output_tokens BETWEEN {_MIN} AND {_MAX}",
    )


def downgrade() -> None:
    op.drop_constraint("ck_llm_models_max_output_tokens", _TABLE, type_="check")
    op.drop_column(_TABLE, "max_output_tokens")
