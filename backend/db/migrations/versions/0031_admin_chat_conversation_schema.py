"""Add admin_chat_conversations and admin_chat_messages tables."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0031"
down_revision = "0030"


def upgrade() -> None:
    op.create_table(
        "admin_chat_conversations",
        sa.Column("id", sa.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            sa.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index("ix_admin_chat_conversations_user_id", "admin_chat_conversations", ["user_id"])

    op.create_table(
        "admin_chat_messages",
        sa.Column("id", sa.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.UUID(as_uuid=True),
            sa.ForeignKey("admin_chat_conversations.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("sequence", sa.Integer, nullable=False),
        sa.Column("role", sa.Text, nullable=False),
        sa.Column("content", sa.LargeBinary, nullable=False),
        sa.Column("agent_actions", JSONB, nullable=True),
        sa.Column("draft_data", JSONB, nullable=True),
        sa.Column("trace_events", JSONB, nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("role IN ('user', 'assistant')", name="ck_admin_chat_messages_role"),
        sa.UniqueConstraint("conversation_id", "sequence", name="uq_admin_chat_messages_conv_seq"),
    )


def downgrade() -> None:
    op.drop_table("admin_chat_messages")
    op.drop_table("admin_chat_conversations")
