"""Service daemons: the long-running processes a service's container keeps up.

Revision ID: 0208
Revises: 0207
Create Date: 2026-12-15

``services.daemons`` JSONB NULL: the list of daemons the service declares (the JSON of
``ServiceDaemonDefinition``, one object per daemon, at most 4). NULL: none (what every service
had before).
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


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM services WHERE daemons IS NOT NULL LIMIT 1")).first():
        raise RuntimeError(
            "Cannot downgrade 0208 while a service declares daemons: remove them first."
        )
    op.drop_column("services", "daemons")
