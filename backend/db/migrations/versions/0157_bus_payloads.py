"""The bus's large-frame store and the live turn id.

Revision ID: 0157
Revises: 0156
Create Date: 2026-10-23

- ``bus_payloads``: a live frame too large for one notification (Postgres caps
  it at 8 KB) is stored here, encrypted with the conversation owner's key, and
  the notification carries the row's id. ``payload`` is opaque ciphertext;
  ``created_at`` drives the reaper (``backend.services.bus_payloads``), which
  deletes rows after ``BUS_PAYLOAD_TTL_SECONDS``. No foreign keys: a row is
  transient transport state, never a record.
- ``messages.turn_frame_id`` TEXT NULL: the id the live frames of the prompt's
  current attempt carry (``turn_id``), written when the attempt is bound. A
  process that did not start the turn reads it to follow the turn's frames
  (``active_turn`` of the read API, ``watch``).

Downgrade drops both.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0157"
down_revision = "0156"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "bus_payloads",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("payload", sa.LargeBinary, nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index("ix_bus_payloads_created_at", "bus_payloads", ["created_at"])
    op.add_column("messages", sa.Column("turn_frame_id", sa.Text, nullable=True))


def downgrade() -> None:
    op.drop_column("messages", "turn_frame_id")
    op.drop_index("ix_bus_payloads_created_at", table_name="bus_payloads")
    op.drop_table("bus_payloads")
