"""message_attachments: storage_backend + object_key + nullable data.

Revision ID: 0101
Revises: 0100
Create Date: 2026-09-16

Additive migration for the ``BlobStore`` interface (see the
decision 2026-09-16). Today every
attachment's ciphertext lives in ``data`` (BYTEA NOT NULL). This adds:

  - ``storage_backend TEXT NOT NULL DEFAULT 'postgres'`` (CHECK IN
    ``'postgres'``/``'filesystem'``/``'s3'`` — the full set the eventual
    filesystem/S3 backends will use, though only ``postgres`` has a real
    ``BlobStore`` implementation as of this migration; see
    ``backend/storage/__init__.py``) — which backend THIS row's bytes
    actually live under. Read at dual-read time by
    ``backend.services.conversations`` off the row itself, never off the
    process-wide ``BLOB_STORE`` setting, so a fleet with rows written under
    different backends over time always reads each one correctly.
  - ``object_key TEXT NULL`` — the opaque, sharded key
    (``backend.storage.build_object_key``) a real object-store backend
    writes under. NULL for a ``postgres`` row, which has no
    location independent of its own ``data`` column.
  - ``data`` becomes NULLable — a ``filesystem``/``s3`` row's bytes live
    outside Postgres entirely, so ``data`` is NULL for those.
  - **Full row-contract CHECK** (tightened before
    this migration ever shipped, so no second migration is needed):
    ``(storage_backend = 'postgres' AND data IS NOT NULL AND object_key IS
    NULL) OR (storage_backend <> 'postgres' AND data IS NULL AND
    object_key IS NOT NULL AND object_key <> '')``. The first version of
    this migration only constrained the ``data``/``storage_backend`` half
    (``(storage_backend = 'postgres') = (data IS NOT NULL)``) and left
    ``object_key`` completely unconstrained — a ``filesystem``/``s3`` row
    with a NULL or empty ``object_key`` was silently ACCEPTED, even though
    every doc/docstring in this change already asserted "always NULL for
    postgres, always set otherwise". A write that forgot to record the key
    would have produced a row Postgres happily stored, readable only as a
    lookup under key ``""`` (the ``or ""`` fallback at the two read/delete
    call sites).

No backfill needed: every pre-existing row is implicitly ``postgres`` (the
column default) with ``data`` already populated and ``object_key`` already
NULL, which already satisfies the full CHECK as-is.

Behaviour is unchanged for every existing install — every row defaults to
``storage_backend='postgres'``, and this change's read/write/delete wiring
still resolves to ``PostgresBlobStore`` end to end.

Reversible: downgrade drops the two new CHECKs, ``object_key``,
``storage_backend``, and restores ``data NOT NULL`` — safe because no
backend other than ``postgres`` exists yet to have left a row with
``data IS NULL``. A pre-flight count raises a clear,
actionable error naming exactly how many rows are blocking the downgrade
and what to do about them, rather than letting ``alter_column(...,
nullable=False)`` fail with a raw ``NotNullViolationError`` traceback —
same outcome (downgrade refused, zero rows touched either way), better
message for whoever is mid-rollback.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0101"
down_revision = "0100"
branch_labels = None
depends_on = None

_TABLE = "message_attachments"
_BACKEND_CHECK = "ck_message_attachments_storage_backend"
_CONSISTENCY_CHECK = "ck_message_attachments_backend_data_consistency"
_BACKEND_VALUES = ("postgres", "filesystem", "s3")

# Constrains storage_backend, data AND object_key
# together — a postgres row always has data and never an object_key; every
# other backend always has an object_key (non-empty) and never data.
_CONSISTENCY_EXPR = (
    "(storage_backend = 'postgres' AND data IS NOT NULL AND object_key IS NULL) "
    "OR (storage_backend <> 'postgres' AND data IS NULL AND object_key IS NOT NULL "
    "AND object_key <> '')"
)


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("storage_backend", sa.Text(), nullable=False, server_default="postgres"),
    )
    op.add_column(_TABLE, sa.Column("object_key", sa.Text(), nullable=True))
    op.alter_column(_TABLE, "data", existing_type=sa.LargeBinary(), nullable=True)

    quoted = ", ".join(f"'{v}'" for v in _BACKEND_VALUES)
    op.create_check_constraint(_BACKEND_CHECK, _TABLE, f"storage_backend IN ({quoted})")
    op.create_check_constraint(_CONSISTENCY_CHECK, _TABLE, _CONSISTENCY_EXPR)


def downgrade() -> None:
    bind = op.get_bind()
    blocking = bind.execute(
        sa.text(f"SELECT count(*) FROM {_TABLE} WHERE data IS NULL")  # noqa: S608
    ).scalar_one()
    if blocking:
        raise RuntimeError(
            f"Cannot downgrade migration 0101: {blocking} row(s) in {_TABLE} have "
            "data IS NULL (a non-postgres storage_backend has bytes stored "
            "externally) — this downgrade restores data NOT NULL, which would "
            "otherwise fail with a raw NotNullViolationError. Move those rows back "
            "to the postgres backend first (or delete them), then retry."
        )

    op.drop_constraint(_CONSISTENCY_CHECK, _TABLE, type_="check")
    op.drop_constraint(_BACKEND_CHECK, _TABLE, type_="check")
    op.alter_column(_TABLE, "data", existing_type=sa.LargeBinary(), nullable=False)
    op.drop_column(_TABLE, "object_key")
    op.drop_column(_TABLE, "storage_backend")
