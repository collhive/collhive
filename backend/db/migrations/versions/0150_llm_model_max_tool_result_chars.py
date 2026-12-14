"""Per-model optional max tool result size.

Revision ID: 0150
Revises: 0149
Create Date: 2026-10-21

``llm_models.max_tool_result_chars`` INT NULL, CHECK NULL or 1024..4_194_304
(``ck_llm_models_max_tool_result_chars``): how many characters of one tool
result reach the model that made the call. NULL (every existing row) =
automatic (a share of the model's context window, clamped; see
``backend.constants``). The bounds are ``TOOL_RESULT_CHARS_MIN`` / ``_MAX``
(copied here so the migration never changes with the constants).

Numbered 0150 on top of 0149.

Downgrade: drops the CHECK and the column; a stored limit is lost.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0150"
down_revision = "0149"
branch_labels = None
depends_on = None

_TABLE = "llm_models"
_MIN = 1024
_MAX = 4 * 1024 * 1024


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("max_tool_result_chars", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_llm_models_max_tool_result_chars",
        _TABLE,
        f"max_tool_result_chars IS NULL OR max_tool_result_chars BETWEEN {_MIN} AND {_MAX}",
    )


def downgrade() -> None:
    op.drop_constraint("ck_llm_models_max_tool_result_chars", _TABLE, type_="check")
    op.drop_column(_TABLE, "max_tool_result_chars")
