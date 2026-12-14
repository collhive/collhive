"""Partial index for paused chat turns.

Revision ID: 0162
Revises: 0161
Create Date: 2026-10-26

The platform-activity view lists paused turns (``turn_status = 'paused'``) on
every poll. ``ix_messages_turn_active`` and ``ix_messages_turn_queue`` cover
only queued/running prompts, so that read was a sequential scan of ``messages``.
``ix_messages_turn_paused``: partial index on ``created_at`` for the paused
rows - a handful at any time, so the index stays tiny.

Downgrade: drops the index.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0162"
down_revision = "0161"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_messages_turn_paused",
        "messages",
        ["created_at"],
        postgresql_where=sa.text("turn_status = 'paused'"),
    )


def downgrade() -> None:
    op.drop_index("ix_messages_turn_paused", table_name="messages")
