import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from backend.db.base import Base
from backend.db.constants import NOW, AdminChatFileDirection, sql_in


class AdminChatConversation(Base):
    __tablename__ = "admin_chat_conversations"
    __table_args__ = (
        sa.CheckConstraint(
            "(rolling_summary IS NULL) = (summary_through_sequence IS NULL)",
            name="ck_admin_chat_conversations_summary_pair",
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    # The Admin Assistant's rolling summary (encrypted with the
    # admin's key) and its cursor - see ``Conversation.rolling_summary``.
    rolling_summary = sa.Column(sa.LargeBinary, nullable=True)
    summary_through_sequence = sa.Column(sa.Integer, nullable=True)


class AdminChatMessage(Base):
    __tablename__ = "admin_chat_messages"
    __table_args__ = (
        sa.CheckConstraint("role IN ('user', 'assistant')", name="ck_admin_chat_messages_role"),
        sa.UniqueConstraint("conversation_id", "sequence", name="uq_admin_chat_messages_conv_seq"),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("admin_chat_conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sequence = sa.Column(sa.Integer, nullable=False)
    role = sa.Column(sa.Text, nullable=False)
    content = sa.Column(sa.LargeBinary, nullable=False)
    agent_actions = sa.Column(JSONB, nullable=True)
    draft_data = sa.Column(JSONB, nullable=True)
    trace_events = sa.Column(JSONB, nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class AdminChatFile(Base):
    """A file in the Admin Assistant's conversation (migration 0183).

    ``direction`` ``upload``: the admin attached it to a prompt; ``download``: a tool produced it
    for them. ``number`` is the file's token in the conversation (``<attachment:N>``, unique per
    conversation; a sent file's number is never reused): the model sees the token with the name,
    size and type, never the bytes, and passes the token to a tool. ``data`` is ciphertext under
    the owner's key
    (``encrypt_attachment_data``), NULL once ``expires_at`` has passed (the reaper) - the metadata
    stays so the panel can mark the chip expired. ``message_id`` is NULL while the file is pending
    (an upload not sent yet; a download of the turn in progress). Rows go with their conversation
    (a reset) and with their message."""

    __tablename__ = "admin_chat_files"
    __table_args__ = (
        sa.CheckConstraint(
            sql_in("direction", AdminChatFileDirection), name="ck_admin_chat_files_direction"
        ),
        sa.CheckConstraint("size >= 0", name="ck_admin_chat_files_size"),
        sa.UniqueConstraint("conversation_id", "number", name="uq_admin_chat_files_conv_number"),
        sa.Index(
            "ix_admin_chat_files_expires_at",
            "expires_at",
            postgresql_where=sa.text("data IS NOT NULL"),
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("admin_chat_conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    message_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("admin_chat_messages.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    number = sa.Column(sa.Integer, nullable=False)
    # The turn that produced a download (NULL for an upload, or a download made outside a turn):
    # a pending download belongs to ITS turn, never to another's answer.
    turn_id = sa.Column(UUID(as_uuid=True), nullable=True)
    direction = sa.Column(sa.Text, nullable=False)
    name = sa.Column(sa.Text, nullable=False)
    content_type = sa.Column(sa.Text, nullable=False)
    size = sa.Column(sa.Integer, nullable=False)
    data = sa.Column(sa.LargeBinary, nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    expires_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False)
