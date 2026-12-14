"""Index ``audit_tool_calls (conversation_id, timestamp)``.

Revision ID: 0167
Revises: 0166
Create Date: 2026-10-28

The ORM declared ``index=True`` on ``audit_tool_calls.conversation_id`` but no
migration ever created it, so every filter on the column (the retry/continue
attempts lookup, an environment session's owner filter, and the
``ON DELETE SET NULL`` action when a conversation is deleted) scanned the whole
append-only table. Adds the composite the readers want: equality on
``conversation_id``, ordered / ranged by ``timestamp``.

Plain ``CREATE INDEX`` takes a lock that blocks audit writes while it builds;
the migration runs at container start, before the app takes traffic.

Downgrade: drops the index.
"""

from __future__ import annotations

from alembic import op

revision = "0167"
down_revision = "0166"
branch_labels = None
depends_on = None

INDEX = "ix_audit_tool_calls_conversation_id_timestamp"


def upgrade() -> None:
    op.create_index(INDEX, "audit_tool_calls", ["conversation_id", "timestamp"])


def downgrade() -> None:
    op.drop_index(INDEX, table_name="audit_tool_calls")
