"""A service's threads per call.

Revision ID: 0186
Revises: 0185
Create Date: 2026-11-04

``services.call_nproc`` (INTEGER NOT NULL, default 64, CHECK 64..512): the process and thread
limit of each call (``prlimit --nproc``; RLIMIT_NPROC counts threads). A headless browser needs
about 130 threads per call. Every existing service keeps 64, what every call has always had.
The container's pids limit follows it (base + concurrent calls * this).

Downgrade refuses while any service has another value (the old model could not express it, and
resetting it would silently break what the service does); otherwise it drops the CHECK and the
column. The bounds are frozen here as literals, never imported.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0186"
down_revision = "0185"
branch_labels = None
depends_on = None

_TABLE = "services"
_CK = "ck_services_call_nproc"


def upgrade() -> None:
    op.add_column(
        _TABLE, sa.Column("call_nproc", sa.Integer, nullable=False, server_default=sa.text("64"))
    )
    op.create_check_constraint(_CK, _TABLE, "call_nproc BETWEEN 64 AND 512")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM services WHERE call_nproc <> 64 LIMIT 1")).first():
        raise RuntimeError(
            "Cannot downgrade 0186 while a service has threads per call other than 64: set "
            "them back to 64 first."
        )
    op.drop_constraint(_CK, _TABLE, type_="check")
    op.drop_column(_TABLE, "call_nproc")
