"""The runner a service's data volume was last seen on.

Revision ID: 0207
Revises: 0206
Create Date: 2026-12-15

``services.storage_volume_runner_id`` UUID NULL (FK ``sandbox_runners`` ON DELETE SET NULL): written
by the backend's reconcile of the runners' data volumes whenever a runner's listing has a volume
for the service. The ``forget_user`` worker refuses to run a job (it fails and is retried) when the
service's effective runner is another one, since the hook would "succeed" on an empty folder while
the data stays on the old runner. NULL: never seen (or deleted, or moved while empty): no check.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0207"
down_revision = "0206"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "services",
        sa.Column(
            "storage_volume_runner_id",
            UUID(as_uuid=True),
            sa.ForeignKey("sandbox_runners.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("services", "storage_volume_runner_id")
