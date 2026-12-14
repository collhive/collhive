"""The Admin Assistant's files.

Revision ID: 0183
Revises: 0182
Create Date: 2026-11-03

``admin_chat_files``: a file in the Admin Assistant's conversation - one the admin attached to a
prompt (``upload``: a definition to import, a file for Try it) or one a tool produced for them
(``download``: an export, a file a Try it sent; ``turn_id`` names the turn that produced it, so a
pending download is only ever attached to that turn's own reply). ``number`` is its token in the conversation
(``<attachment:N>``, unique per conversation); ``data`` is ciphertext under the owner's key and is
NULL once ``expires_at`` has passed (the housekeeping reaper), the row staying so the panel can
mark the chip expired. ``message_id`` is NULL while the file is pending. Rows go with their
conversation (a reset) and with their message.

Downgrade drops the table; the conversation and its messages survive.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0183"
down_revision = "0182"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admin_chat_files",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "conversation_id",
            UUID(as_uuid=True),
            sa.ForeignKey("admin_chat_conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "message_id",
            UUID(as_uuid=True),
            sa.ForeignKey("admin_chat_messages.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("number", sa.Integer, nullable=False),
        sa.Column("turn_id", UUID(as_uuid=True), nullable=True),
        sa.Column("direction", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("content_type", sa.Text, nullable=False),
        sa.Column("size", sa.Integer, nullable=False),
        sa.Column("data", sa.LargeBinary, nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.CheckConstraint(
            "direction IN ('upload', 'download')", name="ck_admin_chat_files_direction"
        ),
        sa.CheckConstraint("size >= 0", name="ck_admin_chat_files_size"),
        sa.UniqueConstraint("conversation_id", "number", name="uq_admin_chat_files_conv_number"),
    )
    op.create_index("ix_admin_chat_files_conversation_id", "admin_chat_files", ["conversation_id"])
    op.create_index("ix_admin_chat_files_message_id", "admin_chat_files", ["message_id"])
    op.create_index(
        "ix_admin_chat_files_expires_at",
        "admin_chat_files",
        ["expires_at"],
        postgresql_where=sa.text("data IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_table("admin_chat_files")
