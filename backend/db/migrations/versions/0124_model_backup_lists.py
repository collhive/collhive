"""Model-setting backup lists: one table per owner kind; today's single
backups migrated into them.

Revision ID: 0124
Revises: 0123
Create Date: 2026-10-06

every model setting is a primary model plus an ordered BACKUP
LIST whose entries are each a single model or a named chain
(``model_chains``, migration 0123). The primary stays a column on its
owner; the list lives in one table per owner kind, so every
foreign key is real:

- ``persona_backup_entries (persona_id, position, model_id, chain_id)`` —
  ``persona_id`` FK ``ON DELETE CASCADE``.
- ``skill_backup_entries (skill_id, position, model_id, chain_id)`` — the
  backups of ``skills.subagent_model_id``'s override; ``skill_id`` FK
  ``ON DELETE CASCADE``.
- ``system_backup_entries (setting, position, model_id, chain_id)`` —
  ``setting`` IN ('supervisor', 'admin_agent', 'title_generator', 'guard')
  (``ck_system_backup_entries_setting``, mirrors ``SystemModelSetting``),
  one list per ``system_config.<setting>_model_id``.

Every table: PRIMARY KEY (owner, position); ``position >= 0``; EXACTLY one
of ``model_id`` / ``chain_id`` (``ck_<table>_one_target``); a model, and a
chain, at most once per list (``uq_<table>_model`` / ``uq_<table>_chain``);
``model_id`` FK ``ON DELETE CASCADE`` (a deleted model leaves every list;
the delete-impact dry runs name the lists beforehand);
``chain_id`` FK ``ON DELETE RESTRICT`` (the race backstop behind the chain
service's 409 for a chain in use).

**Data (behaviour identical after upgrade):** a set
``system_config.supervisor_backup_model_id`` becomes a one-entry
``supervisor`` list holding that model, and each set
``personas.backup_model_id`` a one-entry list for its persona. No chains
are created. A backup equal to its primary, or set with no primary, is NOT
copied: it was dead at runtime and the new validation
refuses it. Then both columns are dropped.

**Downgrade** restores both columns (``ON DELETE SET NULL``, their original
constraint names) from each list's FIRST entry (the lowest stored
position — a model delete can leave a gap at 0) when that entry is a
model; a list that starts with a chain, every later entry, and every
skill / other system-setting list are lost — the pre-0124 schema has
nowhere to hold them.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0124"
down_revision = "0123"
branch_labels = None
depends_on = None

_PERSONA = "persona_backup_entries"
_SKILL = "skill_backup_entries"
_SYSTEM = "system_backup_entries"
# Frozen as literals, never imported from ``SystemModelSetting``: a later
# change to the enum must arrive through its own migration.
_SETTINGS = ("supervisor", "admin_agent", "title_generator", "guard")


def _entry_table(table: str, owner: sa.Column, *extra: sa.SchemaItem) -> None:
    op.create_table(
        table,
        owner,
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column(
            "model_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "chain_id",
            UUID(as_uuid=True),
            sa.ForeignKey("model_chains.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint(owner.name, "position", name=f"{table}_pkey"),
        sa.CheckConstraint(
            "(model_id IS NULL) <> (chain_id IS NULL)", name=f"ck_{table}_one_target"
        ),
        sa.CheckConstraint("position >= 0", name=f"ck_{table}_position"),
        sa.UniqueConstraint(owner.name, "model_id", name=f"uq_{table}_model"),
        sa.UniqueConstraint(owner.name, "chain_id", name=f"uq_{table}_chain"),
        *extra,
    )
    op.create_index(f"ix_{table}_model_id", table, ["model_id"])
    op.create_index(f"ix_{table}_chain_id", table, ["chain_id"])


def upgrade() -> None:
    _entry_table(
        _PERSONA,
        sa.Column(
            "persona_id",
            UUID(as_uuid=True),
            sa.ForeignKey("personas.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    _entry_table(
        _SKILL,
        sa.Column(
            "skill_id",
            UUID(as_uuid=True),
            sa.ForeignKey("skills.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    quoted = ", ".join(f"'{s}'" for s in _SETTINGS)
    _entry_table(
        _SYSTEM,
        sa.Column("setting", sa.Text(), nullable=False),
        sa.CheckConstraint(f"setting IN ({quoted})", name="ck_system_backup_entries_setting"),
    )

    # Today's single backups become one-entry lists.
    # Not copied: a backup equal to its primary, or one with
    # no primary — both legal before 0124, both already dead at runtime
    # (the fallback never used the backup without a primary, and the same
    # model again is no fallback), and both refused by the new shared
    # validation, which would leave the owner's page unable to save.
    op.execute(
        f"INSERT INTO {_SYSTEM} (setting, position, model_id) "
        "SELECT 'supervisor', 0, supervisor_backup_model_id FROM system_config "
        "WHERE supervisor_backup_model_id IS NOT NULL AND supervisor_model_id IS NOT NULL "
        "AND supervisor_backup_model_id IS DISTINCT FROM supervisor_model_id"
    )
    op.execute(
        f"INSERT INTO {_PERSONA} (persona_id, position, model_id) "
        "SELECT id, 0, backup_model_id FROM personas "
        "WHERE backup_model_id IS NOT NULL AND model_id IS NOT NULL "
        "AND backup_model_id IS DISTINCT FROM model_id"
    )

    op.drop_column("system_config", "supervisor_backup_model_id")
    op.drop_column("personas", "backup_model_id")


def downgrade() -> None:
    op.add_column(
        "system_config",
        sa.Column(
            "supervisor_backup_model_id",
            UUID(as_uuid=True),
            sa.ForeignKey(
                "llm_models.id",
                ondelete="SET NULL",
                name="system_config_supervisor_backup_model_id_fkey",
            ),
            nullable=True,
        ),
    )
    op.add_column(
        "personas",
        sa.Column(
            "backup_model_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id", ondelete="SET NULL", name="fk_personas_backup_model_id"),
            nullable=True,
        ),
    )
    # Each list's FIRST entry, when it is a model (a leading chain has no
    # pre-0124 home: the column stays NULL).
    op.execute(
        "UPDATE system_config SET supervisor_backup_model_id = ("
        f"SELECT model_id FROM {_SYSTEM} WHERE setting = 'supervisor' "
        "ORDER BY position LIMIT 1)"
    )
    op.execute(
        "UPDATE personas p SET backup_model_id = ("
        f"SELECT e.model_id FROM {_PERSONA} e WHERE e.persona_id = p.id "
        "ORDER BY e.position LIMIT 1)"
    )

    for table in (_SYSTEM, _SKILL, _PERSONA):
        op.drop_index(f"ix_{table}_chain_id", table_name=table)
        op.drop_index(f"ix_{table}_model_id", table_name=table)
        op.drop_table(table)
