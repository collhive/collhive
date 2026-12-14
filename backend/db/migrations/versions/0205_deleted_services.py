"""A tombstone for each deleted service.

Revision ID: 0205
Revises: 0204
Create Date: 2026-12-14

``deleted_services`` (service_id UUID PK, deleted_at timestamptz): written in the same transaction
as a service's deletion. The reconcile of the runners' data volumes removes the volume of a
service that no longer exists only when it finds the id here, so a backend pointed at another or
an empty database can never remove data it has not itself seen deleted. Existing deletions have
no tombstone: their volumes (if a delete failed) are reported, not removed.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0205"
down_revision = "0204"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "deleted_services",
        sa.Column("service_id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "deleted_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )


def downgrade() -> None:
    op.drop_table("deleted_services")
