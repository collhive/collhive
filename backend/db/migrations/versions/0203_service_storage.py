"""A service's optional persistent data folder.

Revision ID: 0203
Revises: 0202
Create Date: 2026-12-14

``services.storage_enabled`` (BOOLEAN NOT NULL, default false) turns the folder on;
``services.storage_size_mb`` (INTEGER NOT NULL, default 512, CHECK 16..10240) is the size it may
grow to (measured and enforced later). Both are NOT NULL with a default so an existing service
is exactly what it was: no folder. The size keeps a value while the folder is off, so switching it
on again offers the last one. The bounds are frozen here as literals, never imported.

Downgrade refuses while any service has the folder on (the old model could not express it, and
dropping the column would silently lose that the service keeps data); otherwise it drops the
CHECK and both columns.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0203"
down_revision = "0202"
branch_labels = None
depends_on = None

_TABLE = "services"
_CK = "ck_services_storage_size_mb"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("storage_enabled", sa.Boolean, nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        _TABLE,
        sa.Column("storage_size_mb", sa.Integer, nullable=False, server_default=sa.text("512")),
    )
    op.create_check_constraint(_CK, _TABLE, "storage_size_mb BETWEEN 16 AND 10240")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM services WHERE storage_enabled LIMIT 1")).first():
        raise RuntimeError(
            "Cannot downgrade 0203 while a service has its data folder on: turn it off first."
        )
    op.drop_constraint(_CK, _TABLE, type_="check")
    op.drop_column(_TABLE, "storage_size_mb")
    op.drop_column(_TABLE, "storage_enabled")
