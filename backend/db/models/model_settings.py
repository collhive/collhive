"""SQLAlchemy ORM models for the model lists
(migration 0124; the whole setting, migration 0166).

Every model setting is ONE ordered list whose entries are each a single
model or a named chain (``model_chains``); entry 1 is the first choice. The
list lives here, one table per owner kind so every
foreign key is real:

  persona_model_entries — a persona's list
  persona_check_model_entries — a persona's Answer check list (migration 0221; may be empty —
                          empty means the persona offers no answer check)
  skill_model_entries   — a skill's model-override list (empty = use the
                          offering persona's list)
  system_model_entries  — one list per ``system_config`` setting, keyed by
                          its name (``SystemModelSetting``)

(Named ``*_backup_entries``, when the primary joined the list as
entry 1 and "backup" stopped being the right word.)

Every row is one entry at a 0-based ``position``, holding EXACTLY one of
``model_id`` / ``chain_id`` (``ck_<table>_one_target``). The primary key is
(owner, position); a model or a chain appears at most once per list.

- ``model_id`` FK ``ON DELETE RESTRICT``: a model that appears in a list
  cannot be deleted (it used to be CASCADE, a
  backup silently leaving its lists). ``backend.services.llm_models`` and
  ``providers`` refuse the delete first (409 naming every list, directly or
  through a chain); the FK is the race backstop. Reads return entries in
  stored position order (a list may start at any position).
- ``chain_id`` FK ``ON DELETE RESTRICT``: a chain in use cannot be deleted.
  ``backend.services.model_chains.delete_model_chain`` refuses it first
  (409 naming every user, through the usage finders
  ``backend.services.model_settings`` registers); the FK is the race
  backstop.

``backend.services.model_settings`` is the ONE owner of these tables:
validation, persistence, batched loads and the runtime expansion.
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import declared_attr

from backend.db.base import Base
from backend.db.constants import SystemModelSetting, sql_in


def _shared_table_args(table: str, owner: str) -> tuple:
    """The keys, CHECKs and indexes every model-entry table carries — the
    migration (0124) spells the same names."""
    return (
        sa.PrimaryKeyConstraint(owner, "position", name=f"{table}_pkey"),
        sa.CheckConstraint(
            "(model_id IS NULL) <> (chain_id IS NULL)", name=f"ck_{table}_one_target"
        ),
        sa.CheckConstraint("position >= 0", name=f"ck_{table}_position"),
        sa.UniqueConstraint(owner, "model_id", name=f"uq_{table}_model"),
        sa.UniqueConstraint(owner, "chain_id", name=f"uq_{table}_chain"),
        sa.Index(f"ix_{table}_model_id", "model_id"),
        sa.Index(f"ix_{table}_chain_id", "chain_id"),
    )


class _EntryColumns:
    """The entry columns every model-entry table shares; each subclass adds
    its owner column and its ``__table_args__`` (``_shared_table_args``)."""

    position = sa.Column(sa.Integer, nullable=False)

    @declared_attr
    def model_id(cls):  # noqa: N805 — declared_attr receives the class
        return sa.Column(
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id", ondelete="RESTRICT"),
            nullable=True,
        )

    @declared_attr
    def chain_id(cls):  # noqa: N805
        return sa.Column(
            UUID(as_uuid=True),
            sa.ForeignKey("model_chains.id", ondelete="RESTRICT"),
            nullable=True,
        )


class PersonaModelEntry(_EntryColumns, Base):
    """One entry of a persona's model list. Deleting the persona drops its
    list (``ON DELETE CASCADE``)."""

    __tablename__ = "persona_model_entries"
    __table_args__ = _shared_table_args("persona_model_entries", "persona_id")

    persona_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("personas.id", ondelete="CASCADE"),
        nullable=False,
    )


class PersonaCheckModelEntry(_EntryColumns, Base):
    """One entry of a persona's Answer check list: the models that review an answer the persona
    wrote. Deleting the persona drops its list. Unlike the persona's own list it may be empty:
    empty means the persona offers no check."""

    __tablename__ = "persona_check_model_entries"
    __table_args__ = _shared_table_args("persona_check_model_entries", "persona_id")

    persona_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("personas.id", ondelete="CASCADE"),
        nullable=False,
    )


class SkillModelEntry(_EntryColumns, Base):
    """One entry of a skill's model-override list. Deleting the skill drops
    its list."""

    __tablename__ = "skill_model_entries"
    __table_args__ = _shared_table_args("skill_model_entries", "skill_id")

    skill_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("skills.id", ondelete="CASCADE"),
        nullable=False,
    )


class SystemModelEntry(_EntryColumns, Base):
    """One entry of a ``system_config`` setting's model list; ``setting``
    names the setting (``SystemModelSetting``) — ``system_config`` is a
    singleton, so the setting name is the whole owner key."""

    __tablename__ = "system_model_entries"
    __table_args__ = (
        *_shared_table_args("system_model_entries", "setting"),
        sa.CheckConstraint(
            sql_in("setting", SystemModelSetting), name="ck_system_model_entries_setting"
        ),
    )

    setting = sa.Column(sa.Text, nullable=False)
