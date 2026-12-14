"""Per-process platform activity snapshot.

Revision ID: 0160
Revises: 0159
Create Date: 2026-10-26

``process_activity``: one row per running process (id, role, host/pid label,
the ``application_name`` its connections carry, start, last update, and a
JSONB snapshot of its pool, connection holders and calls in flight). Overwritten
in place every few seconds, never appended; the process deletes its own row on
a clean stop and housekeeping deletes stale ones. No content of any kind is
stored in it.

Downgrade drops the table.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0160"
down_revision = "0159"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "process_activity",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("role", sa.Text, nullable=False),
        sa.Column("label", sa.Text, nullable=False),
        sa.Column("application_name", sa.Text, nullable=False),
        sa.Column(
            "started_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("snapshot", JSONB, nullable=False),
    )
    op.create_index("ix_process_activity_updated_at", "process_activity", ["updated_at"])


def downgrade() -> None:
    op.drop_index("ix_process_activity_updated_at", table_name="process_activity")
    op.drop_table("process_activity")
