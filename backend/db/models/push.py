import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from backend.db.base import Base


class PushSubscription(Base):
    """One device of one employee that asked for notifications (migration 0224).

    The browser's push subscription: ``endpoint``, ``p256dh`` and ``auth`` are encrypted with the
    platform key (``credential_crypto``) and never returned, shown or logged; ``endpoint_hash`` (the
    SHA-256 of the endpoint, hex) finds the row without decrypting and identifies "this device"
    to the chat, which derives the same hash from the subscription its browser keeps. Unique:
    one browser install is one row, whoever signed in last owns it.

    ``viewing_conversation_id`` / ``viewing_at`` are the device's last presence report (the chat
    page is visible and shows that conversation); a notification for that conversation is skipped
    while the report is fresh (``PUSH_PRESENCE_FRESH_SECONDS``). No FK: a deleted conversation
    simply never matches.
    """

    __tablename__ = "push_subscriptions"
    __table_args__ = (
        sa.UniqueConstraint("endpoint_hash", name="uq_push_subscriptions_endpoint_hash"),
        sa.Index("ix_push_subscriptions_user_id", "user_id"),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    endpoint_hash = sa.Column(sa.Text, nullable=False)
    endpoint = sa.Column(sa.LargeBinary, nullable=False)  # pgcrypto BYTEA
    p256dh = sa.Column(sa.LargeBinary, nullable=False)  # pgcrypto BYTEA
    auth = sa.Column(sa.LargeBinary, nullable=False)  # pgcrypto BYTEA
    notify_answers = sa.Column(
        sa.Boolean, nullable=False, default=True, server_default=sa.text("true")
    )
    notify_waiting = sa.Column(
        sa.Boolean, nullable=False, default=True, server_default=sa.text("true")
    )
    notify_automations = sa.Column(
        sa.Boolean, nullable=False, default=True, server_default=sa.text("true")
    )
    label = sa.Column(sa.Text, nullable=True)
    viewing_conversation_id = sa.Column(UUID(as_uuid=True), nullable=True)
    viewing_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    created_at = sa.Column(
        sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")
    )
    last_used_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)


class PushVapidKey(Base):
    """This install's Web Push (VAPID) key pair, generated once on first use (migration 0224).

    A singleton (``CHECK (id = 1)``). ``public_key`` is the uncompressed P-256 point, base64url,
    served to the chat; ``private_key`` is the raw 32-byte scalar, base64url, encrypted with the
    platform key and never shown or returned.
    """

    __tablename__ = "push_vapid_keys"
    __table_args__ = (sa.CheckConstraint("id = 1", name="ck_push_vapid_keys_singleton"),)

    id = sa.Column(sa.Integer, primary_key=True, default=1)
    public_key = sa.Column(sa.Text, nullable=False)
    private_key = sa.Column(sa.LargeBinary, nullable=False)  # pgcrypto BYTEA
    created_at = sa.Column(
        sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")
    )
