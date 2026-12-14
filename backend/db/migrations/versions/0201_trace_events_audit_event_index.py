"""Index ``audit_trace_events (audit_event_id, sequence)``.

Revision ID: 0201
Revises: 0200
Create Date: 2026-12-06

Every reader of a turn's trace (the conversation reload, the retry rule, the prompt
history's routing lookup) filters ``audit_trace_events`` by ``audit_event_id`` and orders
by ``sequence``, but the table had no index on the column: each lookup scanned the whole
append-only table. Adds the composite the readers want.

Plain ``CREATE INDEX`` blocks audit writes while it builds; the migration runs at
container start, before the app takes traffic.

Downgrade: drops the index.
"""

from __future__ import annotations

from alembic import op

revision = "0201"
down_revision = "0200"
branch_labels = None
depends_on = None

INDEX = "ix_audit_trace_events_audit_event_id_sequence"


def upgrade() -> None:
    op.create_index(INDEX, "audit_trace_events", ["audit_event_id", "sequence"])


def downgrade() -> None:
    op.drop_index(INDEX, table_name="audit_trace_events")
