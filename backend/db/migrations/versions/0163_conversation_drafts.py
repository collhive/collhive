"""Server-saved composer drafts (part 2).

Revision ID: 0163
Revises: 0162
Create Date: 2026-10-28

``conversation_drafts``: at most one row per conversation (the conversation id
is the primary key), the text encrypted with the owner's key like
``messages.content``. Both foreign keys cascade, so deleting the conversation
(or the user) removes the draft.

Downgrade: drops the table (saved drafts are lost).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0163"
down_revision = "0162"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "conversation_drafts",
        sa.Column(
            "conversation_id",
            UUID(as_uuid=True),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("content", sa.LargeBinary, nullable=False),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )


def downgrade() -> None:
    op.drop_table("conversation_drafts")
