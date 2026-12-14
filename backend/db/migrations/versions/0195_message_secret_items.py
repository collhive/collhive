"""The reveal box's secrets, stored with the answer.

Revision ID: 0195
Revises: 0194
Create Date: 2026-11-23

Decision 2026-11-23: a secret a built-in handler mints (a new webhook
automation's trigger secret and delivery signing secret) never passes through the model or
the stored answer text; it is handed to the turn as a secret item and shown in a reveal box
under the answer.

* ``messages.secret_items`` (BYTEA, nullable): the items as JSON, encrypted with the owner's
  key like ``messages.content``. NULL for almost every message, and again once the employee
  dismissed them or the housekeeping pass dropped them.
* ``messages.secret_items_expires_at`` (TIMESTAMPTZ, nullable): when they go (24 hours after
  the answer). Kept after the blob is cleared, so a reload can tell "a box was here" from
  "never one".
* ``ix_messages_secret_items_expiry``: a partial index over the few rows that hold a blob.

Downgrade: drops the columns (the stored secrets go with them).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0195"
down_revision = "0194"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("secret_items", sa.LargeBinary(), nullable=True))
    op.add_column(
        "messages", sa.Column("secret_items_expires_at", sa.TIMESTAMP(timezone=True), nullable=True)
    )
    op.create_index(
        "ix_messages_secret_items_expiry",
        "messages",
        ["secret_items_expires_at"],
        postgresql_where=sa.text("secret_items IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_messages_secret_items_expiry", table_name="messages")
    op.drop_column("messages", "secret_items_expires_at")
    op.drop_column("messages", "secret_items")
