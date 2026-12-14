"""The chat runner queue and runner presence.

Revision ID: 0158
Revises: 0157
Create Date: 2026-10-23

- ``messages.turn_request`` JSONB NULL: what a runner needs to run a queued
  prompt besides the prompt itself (the detailed-view and debug switches, the
  invoked skill, the client's turn id, how a pause was answered, what kind of
  attempt it is). Written when the prompt is queued; a prompt with no request is
  still being stored (its intake has not finished) and no runner takes it.
- ``messages.turn_queued_at`` TIMESTAMPTZ NULL: when the attempt entered the
  queue - runners claim oldest first, and the dashboard shows the oldest wait.
  Backfilled for queued and running rows from their heartbeat.
- ``messages.turn_runner_id`` UUID NULL: the runner that claimed the running
  attempt (no foreign key: runner rows are transient presence).
- ``messages.turn_requeues`` INTEGER NOT NULL DEFAULT 0: how many times the
  prompt's turn was put back on the queue after its runner died (at most 2); a graceful hand-off at
  shutdown is not counted.
- ``ix_messages_turn_queue``: partial index on ``turn_queued_at`` for the
  queued rows, what a claim scans; ``ix_messages_turn_active``: partial index on
  ``heartbeat_at`` for the queued and running rows, what the dead-turn sweep and
  the dashboard scan (they stay small however large ``messages`` grows).
- ``chat_runners``: one row per live chat runner (id, host/process label, start,
  a heartbeat every few seconds, slots in use, cap). Transient presence, not a
  record: a runner deletes its row on a clean stop and housekeeping deletes
  stale ones.

Downgrade drops all of it.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0158"
down_revision = "0157"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("turn_request", JSONB, nullable=True))
    op.add_column(
        "messages", sa.Column("turn_queued_at", sa.TIMESTAMP(timezone=True), nullable=True)
    )
    op.add_column("messages", sa.Column("turn_runner_id", UUID(as_uuid=True), nullable=True))
    op.add_column(
        "messages",
        sa.Column("turn_requeues", sa.Integer, nullable=False, server_default="0"),
    )
    op.execute(
        "UPDATE messages SET turn_queued_at = COALESCE(heartbeat_at, created_at) "
        "WHERE turn_status IN ('queued', 'running')"
    )
    op.create_index(
        "ix_messages_turn_queue",
        "messages",
        ["turn_queued_at"],
        postgresql_where=sa.text("turn_status = 'queued'"),
    )
    op.create_index(
        "ix_messages_turn_active",
        "messages",
        ["heartbeat_at"],
        postgresql_where=sa.text("turn_status IN ('queued', 'running')"),
    )
    op.create_table(
        "chat_runners",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("label", sa.Text, nullable=False),
        sa.Column(
            "started_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "heartbeat_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("slots_in_use", sa.Integer, nullable=False, server_default="0"),
        sa.Column("cap", sa.Integer, nullable=False),
    )
    op.create_index("ix_chat_runners_heartbeat_at", "chat_runners", ["heartbeat_at"])


def downgrade() -> None:
    op.drop_index("ix_chat_runners_heartbeat_at", table_name="chat_runners")
    op.drop_table("chat_runners")
    op.drop_index("ix_messages_turn_active", table_name="messages")
    op.drop_index("ix_messages_turn_queue", table_name="messages")
    op.drop_column("messages", "turn_requeues")
    op.drop_column("messages", "turn_runner_id")
    op.drop_column("messages", "turn_queued_at")
    op.drop_column("messages", "turn_request")
