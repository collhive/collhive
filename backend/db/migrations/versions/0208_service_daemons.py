"""Service daemons: the long-running processes a service's container keeps up.

Revision ID: 0208
Revises: 0207
Create Date: 2026-12-15

``services.daemons`` JSONB NULL: the list of daemons the service's DRAFT declares (the JSON of
``ServiceDaemonDefinition``, one object per daemon, at most 4), edited like the draft's code and
packages. ``service_revisions.daemons`` JSONB NULL: the same list frozen on a revision when it is
queued, which is what a container runs (the published revision's). NULL: none (what every
service and revision had before).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0208"
down_revision = "0207"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("services", sa.Column("daemons", JSONB(none_as_null=True), nullable=True))
    op.add_column(
        "service_revisions", sa.Column("daemons", JSONB(none_as_null=True), nullable=True)
    )


def downgrade() -> None:
    bind = op.get_bind()
    for table in ("services", "service_revisions"):
        if bind.execute(
            sa.text(f"SELECT 1 FROM {table} WHERE daemons IS NOT NULL LIMIT 1")
        ).first():
            raise RuntimeError(
                "Cannot downgrade 0208 while a service or one of its versions declares "
                "daemons: remove them first."
            )
    op.drop_column("service_revisions", "daemons")
    op.drop_column("services", "daemons")
