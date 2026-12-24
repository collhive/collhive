"""Chained personas: the cap per turn and the step of a stored answer.

Revision ID: 0214
Revises: 0213
Create Date: 2026-12-24

A chat turn can be answered by several of the conversation's personas in turn, each in its
own bubble.

* ``system_config.chat_max_personas_per_turn`` INTEGER NOT NULL DEFAULT 3 (CHECK 1..10): the
  most personas that may answer one turn. 1 turns chaining off. Every existing install gets 3,
  which changes nothing for a conversation with one persona.
* ``messages.chain_step`` SMALLINT, nullable (CHECK >= 1 when set): which step of a chained
  turn an assistant message is. NULL on the first bubble of every turn and on every message
  stored before this migration.

Reversible: the downgrade drops the two columns (a chained turn's later bubbles stay as
ordinary assistant messages).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0214"
down_revision = "0213"
branch_labels = None
depends_on = None

_CAP_CK = "ck_system_config_chat_max_personas_per_turn"
_STEP_CK = "ck_messages_chain_step"


def upgrade() -> None:
    op.add_column(
        "system_config",
        sa.Column("chat_max_personas_per_turn", sa.Integer(), nullable=False, server_default="3"),
    )
    op.create_check_constraint(
        _CAP_CK, "system_config", "chat_max_personas_per_turn BETWEEN 1 AND 10"
    )
    op.add_column("messages", sa.Column("chain_step", sa.SmallInteger(), nullable=True))
    op.create_check_constraint(_STEP_CK, "messages", "chain_step IS NULL OR chain_step >= 1")


def downgrade() -> None:
    op.drop_constraint(_STEP_CK, "messages", type_="check")
    op.drop_column("messages", "chain_step")
    op.drop_constraint(_CAP_CK, "system_config", type_="check")
    op.drop_column("system_config", "chat_max_personas_per_turn")
