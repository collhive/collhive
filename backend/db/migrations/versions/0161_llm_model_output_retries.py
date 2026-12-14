"""Per-model output retries on ``llm_models``.

Revision ID: 0161
Revises: 0160
Create Date: 2026-10-26

a sixth retry setting: ``output_retries`` INT NOT NULL DEFAULT 2,
CHECK 0..5 — how many times pydantic-ai re-asks the model when its reply is
not the output the call required (prose where a tool call was required) before
the run fails. 2 is pydantic-ai's own default and what every agent was built
with, so every existing model keeps today's behaviour (server default).

The revision id is a literal in this file only (``revision`` / the file name).

Downgrade: drops the CHECK and the column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0161"
down_revision = "0160"
branch_labels = None
depends_on = None

_TABLE = "llm_models"
_CHECK = "ck_llm_models_output_retries"

# Frozen as literals (never imported from backend.constants): a migration
# states the schema as it was decided, whatever the constants later become.
_DEFAULT = 2
_MIN, _MAX = 0, 5


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(
            "output_retries",
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_DEFAULT)),
        ),
    )
    op.create_check_constraint(_CHECK, _TABLE, f"output_retries BETWEEN {_MIN} AND {_MAX}")


def downgrade() -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, "output_retries")
