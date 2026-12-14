"""The conversation seen marker: ``conversations.last_seen_message_id``.

Revision ID: 0156
Revises: 0155
Create Date: 2026-10-23

- ``conversations.last_seen_message_id`` UUID NULL: the id of the latest message
  (not an automation run's) the owner has seen as the END of a turn - normally
  the latest assistant reply; for a turn that ended with NO reply (a crash, a
  shutdown) the prompt itself (a conversation has one owner, so this is per user
  by construction). The sidebar dot of an ended turn is lit while its end
  message is not this id (``backend.services.conversation_activity``).
  Deliberately no foreign key: it is a marker, not a relation, and a
  conversation <-> message cycle would only complicate the cascade.
- Backfill: every existing conversation starts as SEEN - the marker is set to its
  latest message that is not an automation run's, so an upgrade does not light
  every old conversation.

Downgrade drops the column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0156"
down_revision = "0155"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("last_seen_message_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.execute(
        """
        UPDATE conversations c
        SET last_seen_message_id = latest.id
        FROM (
            SELECT DISTINCT ON (conversation_id) conversation_id, id
            FROM messages
            WHERE automation_run_id IS NULL
            ORDER BY conversation_id, sequence DESC
        ) latest
        WHERE latest.conversation_id = c.id
        """
    )


def downgrade() -> None:
    op.drop_column("conversations", "last_seen_message_id")
