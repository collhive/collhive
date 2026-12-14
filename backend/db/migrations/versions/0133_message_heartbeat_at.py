"""A running chat turn's heartbeat on its prompt.

Revision ID: 0133
Revises: 0132
Create Date: 2026-10-13

``messages.heartbeat_at`` TIMESTAMPTZ NULL. While a chat turn
runs, a background task stamps its prompt (the user message the turn
answers, or the stored prompt a ↻ Retry re-runs) at a fixed interval. ↻
Retry of a prompt with no recorded outcome is refused while that stamp is
fresh and allowed once it goes stale (the process running the turn is
gone). The prompt row is what ``retry_eligibility`` already keys a turn by.

``messages.heartbeat_ended`` BOOLEAN NOT NULL DEFAULT false:
set when the attempt holding the claim ends — however it ends, the
turn's own end or a refusal after the claim — so liveness is "the heartbeat
is fresh and not ended", and no recorded outcome (a fire-and-forget audit
row may land late) ever enters it. A process that dies writes no end; its
stamp goes stale on its own. A new claim clears it.

``messages.heartbeat_claim`` UUID NULL: the token of the
claim the stamp belongs to, fresh per claim. A beat and an end write are
guarded by it, so an older attempt (one that went stale and was claimed
over) can neither refresh nor end a newer claim.

NULL ``heartbeat_at`` means the prompt was stored before this revision:
``retry_eligibility`` keeps the earlier age rule for it. No backfill — an
existing prompt has no heartbeat to report. No index: the columns are read
only by primary key, on the conversation's latest prompt.

Downgrade: drops the three columns.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0133"
down_revision = "0132"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column("heartbeat_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.add_column(
        "messages",
        sa.Column("heartbeat_ended", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "messages",
        sa.Column("heartbeat_claim", postgresql.UUID(as_uuid=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("messages", "heartbeat_claim")
    op.drop_column("messages", "heartbeat_ended")
    op.drop_column("messages", "heartbeat_at")
