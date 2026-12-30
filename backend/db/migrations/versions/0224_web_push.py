"""Phone and desktop notifications: push subscriptions, the install's VAPID key, the switch.

Revision ID: 0224
Revises: 0223
Create Date: 2026-12-30

Decision 2026-12-30 (supersedes the dot-only decision of 2026-10-22): the installed chat can send
a Web Push notification when a turn finished or waits for the employee, or an automation
delivered or failed.

* ``push_subscriptions``: one row per device. ``endpoint`` / ``p256dh`` / ``auth`` are encrypted
  (pgcrypto BYTEA); ``endpoint_hash`` (SHA-256 hex of the endpoint) is the lookup key and is
  unique. Three booleans (default true) pick the kinds sent to the device;
  ``viewing_conversation_id`` / ``viewing_at`` hold the device's last presence report.
  ``user_id`` cascades.
* ``push_vapid_keys``: the install's key pair (a singleton), the private half encrypted.
* ``system_config.push_notifications_enabled`` BOOLEAN NOT NULL DEFAULT true: the workspace
  switch. A constant default adds the column without rewriting the table.

Downgrade drops all three (the subscriptions are gone; each device subscribes again).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0224"
down_revision = "0223"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "push_subscriptions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("endpoint_hash", sa.Text(), nullable=False),
        sa.Column("endpoint", sa.LargeBinary(), nullable=False),
        sa.Column("p256dh", sa.LargeBinary(), nullable=False),
        sa.Column("auth", sa.LargeBinary(), nullable=False),
        sa.Column("notify_answers", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("notify_waiting", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "notify_automations", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column("label", sa.Text(), nullable=True),
        sa.Column("viewing_conversation_id", UUID(as_uuid=True), nullable=True),
        sa.Column("viewing_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("last_used_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.UniqueConstraint("endpoint_hash", name="uq_push_subscriptions_endpoint_hash"),
    )
    op.create_index("ix_push_subscriptions_user_id", "push_subscriptions", ["user_id"])
    op.create_table(
        "push_vapid_keys",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("public_key", sa.Text(), nullable=False),
        sa.Column("private_key", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("id = 1", name="ck_push_vapid_keys_singleton"),
    )
    op.add_column(
        "system_config",
        sa.Column(
            "push_notifications_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )


def downgrade() -> None:
    op.drop_column("system_config", "push_notifications_enabled")
    op.drop_table("push_vapid_keys")
    op.drop_index("ix_push_subscriptions_user_id", table_name="push_subscriptions")
    op.drop_table("push_subscriptions")
