"""audit_oauth_events: denormalise mcp_server_name, make mcp_server_id
nullable with ON DELETE SET NULL, so a server with OAuth consent history
can be deleted.

Revision ID: 0096
Revises: 0095
Create Date: 2026-09-05

``audit_oauth_events.mcp_server_id`` has
been ``NOT NULL`` with a plain (``NO ACTION``) FK since migration 0013 —
so ``delete_mcp_server``/``delete_local_mcp_server``/``delete_wrapper`` all
surfaced a bare ``ForeignKeyViolationError`` 500 for any server an
employee ever consented to, which is very reachable for OAuth-scoped
servers/wrappers and made them permanently undeletable.

The table is append-only (``ARCHITECTURE.md`` Security invariants — no
UPDATE/DELETE methods), so soft-deleting servers or leaving the FK as a
hard blocker were both rejected; the maintainer's decision is to denormalise,
following the precedent ``audit_tool_calls`` already set for exactly this
shape (``skill_name``/``mcp_server`` denormalised ``Text`` columns living
*next to* their FKs, ``backend/db/models/governance.py``):

1. Add ``mcp_server_name`` (``Text``, ``NOT NULL``) and backfill it from
   ``mcp_servers.name`` for every existing row. Every existing row is
   guaranteed a match — the FK being replaced here has never allowed a
   dangling ``mcp_server_id`` to exist. A transient ``server_default=''``
   makes the ``ADD COLUMN ... NOT NULL`` step valid before the backfill
   UPDATE runs; the default is dropped once every row is populated so a
   future INSERT that forgets to supply the name fails loudly instead of
   silently writing ``''`` (new rows write it explicitly at insert time —
   see ``backend/services/_identity_tokens.py``,
   ``backend/services/_oauth_consent.py``).
2. Drop the original unnamed (Postgres-default-named
   ``audit_oauth_events_mcp_server_id_fkey``) FK and recreate it, explicitly
   named ``fk_audit_oauth_events_mcp_server_id`` (matching this repo's
   naming convention for FKs added post-hoc, e.g. migration 0090's
   ``fk_audit_tool_calls_automation_instance_id``), as ``ON DELETE SET
   NULL`` — mirrors ``audit_tool_calls.automation_id``/
   ``automation_instance_id``'s own SET NULL posture: the referenced row
   being deleted must not delete audit history, only clear the link.
   ``mcp_server_id`` itself becomes nullable. The existing
   ``ix_audit_oauth_events_mcp_server_id`` index is untouched — dropping/
   recreating the FK constraint does not touch it.

Reversible in SHAPE, guarded in DATA: downgrade restores the original
NOT NULL + unnamed-NO-ACTION-FK shape, but only when no row has actually
been left with a NULL ``mcp_server_id`` by this migration's whole point —
a server deleted after upgrading has no name to reconstruct a valid
``mcp_server_id`` from (the ORIGINAL server row is gone; ``mcp_server_name``
is intentionally not a foreign key we could reverse-look-up through,
because it's a snapshot of the name at write time, not a live identifier).
Downgrading with such a row present would either violate the restored
NOT NULL constraint or silently fabricate a UUID — neither acceptable for
an append-only table — so downgrade aborts loudly instead (mirrors
migration 0034's abort-on-unmatched-data guard). One narrow exception to
the "write-time snapshot" framing above: a clean downgrade (no server
deleted since upgrading) drops ``mcp_server_name`` outright, so a
subsequent re-upgrade re-runs step 1's backfill and re-derives the name
from whatever ``mcp_servers.name`` reads *at that later moment* — a live
read on that one path, not a replay of the original write-time value
(harmless only because nothing renames a server in between in the round-
trip this migration's own tests exercise).
"""

import sqlalchemy as sa
from alembic import op

revision = "0096"
down_revision = "0095"
branch_labels = None
depends_on = None

_TABLE = "audit_oauth_events"
_FK_NAME = "fk_audit_oauth_events_mcp_server_id"
_ORIGINAL_FK_NAME = "audit_oauth_events_mcp_server_id_fkey"


def upgrade() -> None:
    # 1. Add the denormalised column, NOT NULL via a transient default so
    #    the ADD COLUMN step itself is valid against existing rows.
    op.add_column(
        _TABLE,
        sa.Column("mcp_server_name", sa.Text(), nullable=False, server_default=""),
    )

    # 2. Backfill real names. Every row matches — mcp_server_id has been a
    #    NOT NULL, NO-ACTION-FK'd column since creation (migration 0013),
    #    so no pre-existing row can reference a server that no longer exists.
    op.execute(
        "UPDATE audit_oauth_events a SET mcp_server_name = m.name "
        "FROM mcp_servers m WHERE m.id = a.mcp_server_id"
    )

    # 3. Drop the transient default — a future INSERT must supply the name
    #    explicitly, exactly like audit_tool_calls.mcp_server/skill_name.
    op.alter_column(_TABLE, "mcp_server_name", server_default=None)

    # 4. Swap the FK: drop the original NO-ACTION one, make the column
    #    nullable, recreate it named and ON DELETE SET NULL.
    op.drop_constraint(_ORIGINAL_FK_NAME, _TABLE, type_="foreignkey")
    op.alter_column(_TABLE, "mcp_server_id", nullable=True)
    op.create_foreign_key(
        _FK_NAME,
        _TABLE,
        "mcp_servers",
        ["mcp_server_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    # Abort loudly if this migration's own SET NULL has actually fired for
    # any row — restoring NOT NULL would either violate the constraint or
    # require fabricating an mcp_server_id, and audit_oauth_events is
    # append-only: we never delete or invent audit history to make a
    # downgrade succeed.
    conn = op.get_bind()
    orphans = conn.execute(
        sa.text(f"SELECT COUNT(*) FROM {_TABLE} WHERE mcp_server_id IS NULL")
    ).scalar_one()
    if orphans:
        raise RuntimeError(
            f"Downgrade aborted: {orphans} audit_oauth_events row(s) have "
            "mcp_server_id IS NULL (their server was deleted after this "
            "migration ran). The original NOT NULL FK cannot be restored "
            "without deleting or fabricating audit history, and this table "
            "is append-only — restore-from-backup or accept the new shape."
        )

    op.drop_constraint(_FK_NAME, _TABLE, type_="foreignkey")
    op.alter_column(_TABLE, "mcp_server_id", nullable=False)
    op.create_foreign_key(
        _ORIGINAL_FK_NAME,
        _TABLE,
        "mcp_servers",
        ["mcp_server_id"],
        ["id"],
    )
    op.drop_column(_TABLE, "mcp_server_name")
