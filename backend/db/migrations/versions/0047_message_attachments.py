"""Add message_attachments table for encrypted per-message image storage.

Revision ID: 0047
Revises: 0046
Create Date: 2026-06-24

Changes:
  Creates ``message_attachments`` table.  One message → N attachments (up to
  MAX_IMAGES_PER_MESSAGE, enforced in application code).

  Columns:
    id          UUID PK
    message_id  UUID NOT NULL FK → messages.id ON DELETE CASCADE
    media_type  TEXT NOT NULL (MIME type, e.g. image/png)
    data        BYTEA NOT NULL — image bytes encrypted under the same per-user
                HKDF-SHA256 DEK as messages.content
    byte_size   INTEGER NOT NULL — plaintext byte length (for limits / display)
    created_at  TIMESTAMPTZ NOT NULL default now()

  Index on message_id.

  The ON DELETE CASCADE means the existing conversation_retention_days reaper
  cleans attachments automatically when their parent message is removed.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0047"
down_revision = "0046"
branch_labels = None
depends_on = None

_TABLE = "message_attachments"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "message_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("messages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("media_type", sa.Text(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        f"ix_{_TABLE}_message_id",
        _TABLE,
        ["message_id"],
    )


def downgrade() -> None:
    op.drop_index(f"ix_{_TABLE}_message_id", table_name=_TABLE)
    op.drop_table(_TABLE)
