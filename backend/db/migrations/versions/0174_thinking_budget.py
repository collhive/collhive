"""Per-model optional thinking budget in tokens.

Revision ID: 0174
Revises: 0173
Create Date: 2026-10-30

``llm_models.thinking_budget_tokens`` INT NULL, CHECK NULL or > 0
(``ck_llm_models_thinking_budget_tokens``): sent in each provider's own form
(Gemini ``thinking_budget``, OpenRouter ``reasoning.max_tokens``, a
non-adaptive Anthropic model's ``budget_tokens``) INSTEAD of the thinking
level. NULL (every existing row) = the level only, today's behaviour. Which
models take it, and its ceiling, are the service's rules, not the column's.

Downgrade: drops the CHECK and the column; a stored budget is lost.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0174"
down_revision = "0173"
branch_labels = None
depends_on = None

_TABLE = "llm_models"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("thinking_budget_tokens", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_llm_models_thinking_budget_tokens",
        _TABLE,
        "thinking_budget_tokens IS NULL OR thinking_budget_tokens > 0",
    )


def downgrade() -> None:
    op.drop_constraint("ck_llm_models_thinking_budget_tokens", _TABLE, type_="check")
    op.drop_column(_TABLE, "thinking_budget_tokens")
