"""One model list per setting: the primary becomes entry 1.

Revision ID: 0166
Revises: 0165
Create Date: 2026-10-28

Decision (maintainer, 2026-10-28) — every model setting (the
Supervisor, the Admin Assistant, the title generator, the guard, each
persona, each skill's model override) is ONE ordered list whose entries are
each a model or a chain. Entry 1 is the first choice: a chain there means
its members in order, then the rest of the list. Before this migration the
first choice was a column on the owner and only the backups were a list.

**Schema.** The three backup-entry tables (0124) hold the whole list now, so
they are renamed — their keys, CHECKs and indexes with them:

  persona_backup_entries -> persona_model_entries
  skill_backup_entries   -> skill_model_entries
  system_backup_entries  -> system_model_entries

``model_id`` on an entry becomes ``ON DELETE RESTRICT`` (it was CASCADE): a
model that appears in a list can no longer be deleted out from under it
(the service refuses the delete first, naming the lists; the FK
is the race backstop). The columns ``personas.model_id``,
``skills.subagent_model_id`` and ``system_config.{supervisor, admin_agent,
title_generator, guard}_model_id`` are dropped.

**Data.** Each non-NULL primary becomes position 0 of its owner's list and
the existing entries shift down by one (their order kept; a gap in the
stored positions is kept too — reads order by position). A backup that
named the same model as the primary is dropped (the primary wins; it was a
dead entry at runtime, and the list may hold a model once).

**Downgrade** restores the columns (their original constraint names and
``ON DELETE`` rules) and the 0124 table names and CASCADE:

- a list whose first entry is a MODEL: that model goes back to the column
  and the entry leaves the list (the rest keep their order, renumbered
  from 0);
- a list whose first entry is a CHAIN: the column takes the chain's first
  member (lowest position; NULL for an empty chain) and the chain entry
  STAYS in the list as the first backup;
- an empty list: the column is NULL.

What the downgrade loses: nothing else a pre-0166 schema could hold — but a
persona or setting whose first choice was a chain falls back to ONE member
as its primary (the chain itself stays as its first backup, so the order of
attempts is the same), and a skill override whose list began with a chain
likewise.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0166"
down_revision = "0165"
branch_labels = None
depends_on = None

# (old table, new table, owner column)
_TABLES = (
    ("persona_backup_entries", "persona_model_entries", "persona_id"),
    ("skill_backup_entries", "skill_model_entries", "skill_id"),
    ("system_backup_entries", "system_model_entries", "setting"),
)
# Frozen as literals, never imported from ``SystemModelSetting``.
_SETTINGS = ("supervisor", "admin_agent", "title_generator", "guard")
# The offset used to free position 0 without a transient (owner, position)
# collision: every entry moves up by _BIG, then down by _BIG - 1 (net +1).
_BIG = 1_000_000


def _rename_table(old: str, new: str, owner: str) -> None:
    """Rename a table with its primary key, CHECKs, uniques, indexes and the
    two foreign keys, so the names keep following ``<table>_*`` /
    ``ck_<table>_*`` / ``uq_<table>_*`` / ``ix_<table>_*``."""
    op.rename_table(old, new)
    op.execute(f"ALTER TABLE {new} RENAME CONSTRAINT {old}_pkey TO {new}_pkey")
    for suffix in ("one_target", "position"):
        op.execute(f"ALTER TABLE {new} RENAME CONSTRAINT ck_{old}_{suffix} TO ck_{new}_{suffix}")
    for suffix in ("model", "chain"):
        op.execute(f"ALTER TABLE {new} RENAME CONSTRAINT uq_{old}_{suffix} TO uq_{new}_{suffix}")
    for suffix in ("model_id", "chain_id"):
        op.execute(
            f"ALTER TABLE {new} RENAME CONSTRAINT {old}_{suffix}_fkey TO {new}_{suffix}_fkey"
        )
        op.execute(f"ALTER INDEX ix_{old}_{suffix} RENAME TO ix_{new}_{suffix}")
    if owner != "setting":  # ``system_*`` has no owner FK (``setting`` is text)
        op.execute(f"ALTER TABLE {new} RENAME CONSTRAINT {old}_{owner}_fkey TO {new}_{owner}_fkey")
    if old.startswith("system"):
        op.execute(f"ALTER TABLE {new} RENAME CONSTRAINT ck_{old}_setting TO ck_{new}_setting")


def _set_model_fk(table: str, ondelete: str) -> None:
    op.drop_constraint(f"{table}_model_id_fkey", table, type_="foreignkey")
    op.create_foreign_key(
        f"{table}_model_id_fkey", table, "llm_models", ["model_id"], ["id"], ondelete=ondelete
    )


def _shift_and_prepend(table: str, owner_col: str, sources: list[str]) -> None:
    """Make each primary position 0 of *table*'s list. *sources* are
    ``SELECT <owner key> AS owner_key, <model id> AS model_id …`` queries
    (rows with a NULL primary left out)."""
    union = " UNION ALL ".join(sources)
    # A legacy backup equal to the primary is dead — drop it, the primary wins.
    op.execute(
        f"DELETE FROM {table} e USING ({union}) s "
        f"WHERE e.{owner_col} = s.owner_key AND e.model_id = s.model_id"
    )
    # Every entry moves up by one, collision-free (the primary key is
    # (owner, position) and is checked row by row).
    op.execute(f"UPDATE {table} SET position = position + {_BIG}")
    op.execute(f"UPDATE {table} SET position = position - {_BIG - 1}")
    op.execute(
        f"INSERT INTO {table} ({owner_col}, position, model_id) "
        f"SELECT owner_key, 0, model_id FROM ({union}) s"
    )


def upgrade() -> None:
    for old, new, owner in _TABLES:
        _rename_table(old, new, owner)
        _set_model_fk(new, "RESTRICT")

    # The shift is per TABLE (every entry moves by one): an owner without a
    # primary keeps a list that simply starts at position 1. Reads order by
    # position and nothing assumes a list starts at 0.
    _shift_and_prepend(
        "persona_model_entries",
        "persona_id",
        ["SELECT id AS owner_key, model_id FROM personas WHERE model_id IS NOT NULL"],
    )
    _shift_and_prepend(
        "skill_model_entries",
        "skill_id",
        [
            "SELECT id AS owner_key, subagent_model_id AS model_id FROM skills "
            "WHERE subagent_model_id IS NOT NULL"
        ],
    )
    _shift_and_prepend(
        "system_model_entries",
        "setting",
        [
            f"SELECT '{s}'::text AS owner_key, {s}_model_id AS model_id "
            f"FROM system_config WHERE {s}_model_id IS NOT NULL"
            for s in _SETTINGS
        ],
    )

    op.drop_constraint("fk_personas_model_id", "personas", type_="foreignkey")
    op.drop_column("personas", "model_id")
    op.drop_constraint("skills_subagent_model_id_fkey", "skills", type_="foreignkey")
    op.drop_column("skills", "subagent_model_id")
    for setting in _SETTINGS:
        op.drop_column("system_config", f"{setting}_model_id")


def downgrade() -> None:
    op.add_column(
        "personas",
        sa.Column(
            "model_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id", ondelete="SET NULL", name="fk_personas_model_id"),
            nullable=True,
        ),
    )
    op.add_column(
        "skills",
        sa.Column(
            "subagent_model_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id", name="skills_subagent_model_id_fkey"),
            nullable=True,
        ),
    )
    ondelete = {"title_generator": "SET NULL", "guard": "SET NULL"}
    for setting in _SETTINGS:
        op.add_column(
            "system_config",
            sa.Column(
                f"{setting}_model_id",
                UUID(as_uuid=True),
                sa.ForeignKey(
                    "llm_models.id",
                    ondelete=ondelete.get(setting),
                    name=f"system_config_{setting}_model_id_fkey",
                ),
                nullable=True,
            ),
        )

    # The model a first entry stands for: the model itself, or a chain's
    # first member (lowest position; NULL for an empty chain).
    def first_model(table: str, owner_col: str, owner_ref: str) -> str:
        return (
            "SELECT COALESCE(f.model_id, ("
            "SELECT m.model_id FROM model_chain_members m WHERE m.chain_id = f.chain_id "
            "ORDER BY m.position LIMIT 1)) "
            f"FROM {table} f WHERE f.{owner_col} = {owner_ref} "
            "ORDER BY f.position LIMIT 1"
        )

    op.execute(
        f"UPDATE personas p SET model_id = ({first_model('persona_model_entries', 'persona_id', 'p.id')})"
    )
    op.execute(
        "UPDATE skills s SET subagent_model_id = "
        f"({first_model('skill_model_entries', 'skill_id', 's.id')})"
    )
    for setting in _SETTINGS:
        op.execute(
            f"UPDATE system_config SET {setting}_model_id = "
            f"({first_model('system_model_entries', 'setting', repr(setting))})"
        )

    # A leading MODEL entry now lives in the column: take it out of the list.
    # (A leading chain stays as the first backup.)
    for table, _new, owner_col in ((t[1], t[1], t[2]) for t in _TABLES):
        op.execute(
            f"DELETE FROM {table} e USING ("
            f"SELECT DISTINCT ON ({owner_col}) {owner_col} AS owner_key, position "
            f"FROM {table} ORDER BY {owner_col}, position) f "
            f"WHERE e.{owner_col} = f.owner_key AND e.position = f.position "
            "AND e.model_id IS NOT NULL"
        )
        # Renumber from 0 (collision-free, as in the upgrade).
        op.execute(f"UPDATE {table} SET position = position + {_BIG}")
        op.execute(
            f"UPDATE {table} t SET position = r.rn - 1 FROM ("
            f"SELECT {owner_col} AS owner_key, position, "
            f"row_number() OVER (PARTITION BY {owner_col} ORDER BY position) AS rn "
            f"FROM {table}) r "
            f"WHERE t.{owner_col} = r.owner_key AND t.position = r.position"
        )

    for old, new, owner in _TABLES:
        _set_model_fk(new, "CASCADE")
        _rename_table(new, old, owner)
