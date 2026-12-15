"""Which daemons of a service are given up on, and which already cost a container.

Revision ID: 0209
Revises: 0208
Create Date: 2026-12-15

``services.daemon_state`` JSONB NULL: per revision id, per daemon name, ``{"replaced_at",
"failed_at"}`` (ISO times). A daemon whose restarts ran out (``exhausted``) gets its container
replaced once (``replaced_at``); one that runs out again in the fresh container is ``failed``
(``failed_at``): calls run without it until a cool-down passes, a new revision is published or
an admin restarts it. NULL: nothing to remember (what every service had before). It is state
about the service, not about one container, because it must outlive the container it ended.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0209"
down_revision = "0208"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("services", sa.Column("daemon_state", JSONB(none_as_null=True), nullable=True))


def downgrade() -> None:
    op.drop_column("services", "daemon_state")
