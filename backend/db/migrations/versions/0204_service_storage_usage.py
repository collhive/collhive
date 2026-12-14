"""What the runner last reported of a service's data folder, and the audit types for it.

Revision ID: 0204
Revises: 0203
Create Date: 2026-12-14

Four columns on ``services``, written only by the backend's reconcile of the runners' data volumes
(a column set, not a table: one volume per service, read with the service on every admin page):

* ``storage_volume_exists`` BOOLEAN NOT NULL DEFAULT false: the runner's last listing had a volume
  for the service (kept while storage is off, until its data is deleted).
* ``storage_used_bytes`` BIGINT NULL: the bytes it held when the runner last measured; NULL when
  there is no volume or it has not been measured yet.
* ``storage_locked`` BOOLEAN NOT NULL DEFAULT false: the folder is read-only for calls (full).
* ``storage_measured_at`` TIMESTAMPTZ NULL: when the reconcile last heard from the service's
  runner; NULL until the first one (the usage is then unknown).

``ck_audit_admin_actions_action_type`` gains ``service_storage_changed`` and
``service_storage_deleted``: the current allowed set is read from the constraint itself (the list
is long and other migrations own it), then the two values are added; the downgrade removes them
again and leaves the constraint NOT VALID (the audit table is append-only, the 0177 precedent).
"""

from __future__ import annotations

import re

import sqlalchemy as sa
from alembic import op

revision = "0204"
down_revision = "0203"
branch_labels = None
depends_on = None

_TABLE = "services"
_ADMIN_TABLE = "audit_admin_actions"
_ADMIN_CK = "ck_audit_admin_actions_action_type"
_NEW = ("service_storage_changed", "service_storage_deleted")


def _allowed_actions() -> list[str]:
    row = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
                "JOIN pg_class t ON t.oid = c.conrelid "
                "WHERE c.conname = :n AND t.relname = :t"
            ),
            {"n": _ADMIN_CK, "t": _ADMIN_TABLE},
        )
        .scalar_one()
    )
    return re.findall(r"'([a-z0-9_]+)'", row)


def _set_actions(values: list[str], *, not_valid: bool = False) -> None:
    csv = ", ".join(f"'{v}'" for v in values)
    op.execute(f'ALTER TABLE "{_ADMIN_TABLE}" DROP CONSTRAINT "{_ADMIN_CK}"')
    op.execute(
        f'ALTER TABLE "{_ADMIN_TABLE}" ADD CONSTRAINT "{_ADMIN_CK}" '
        f"CHECK (action_type IN ({csv})){' NOT VALID' if not_valid else ''}"
    )


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(
            "storage_volume_exists", sa.Boolean, nullable=False, server_default=sa.text("false")
        ),
    )
    op.add_column(_TABLE, sa.Column("storage_used_bytes", sa.BigInteger, nullable=True))
    op.add_column(
        _TABLE,
        sa.Column("storage_locked", sa.Boolean, nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        _TABLE, sa.Column("storage_measured_at", sa.TIMESTAMP(timezone=True), nullable=True)
    )
    current = _allowed_actions()
    _set_actions(current + [v for v in _NEW if v not in current])


def downgrade() -> None:
    _set_actions([v for v in _allowed_actions() if v not in _NEW], not_valid=True)
    op.drop_column(_TABLE, "storage_measured_at")
    op.drop_column(_TABLE, "storage_locked")
    op.drop_column(_TABLE, "storage_used_bytes")
    op.drop_column(_TABLE, "storage_volume_exists")
