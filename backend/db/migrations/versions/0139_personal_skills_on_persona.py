"""Personal skills live on the persona they were taught on.

Revision ID: 0139
Revises: 0138
Create Date: 2026-10-19

Retires the per-employee private "My skills" persona.

- Deletes every skill a private persona offers (``personas.owner_user_id IS
  NOT NULL``) — existing personal skills are dropped,
  not re-homed. Their dependents go with them: ``skill_tools``,
  ``persona_skills`` and the backup entries cascade through their FKs; an
  ``automation_blocks`` row pinning one (``source_skill_id`` is RESTRICT, a
  library_skill block with no skill is meaningless) is deleted together with
  its ``automation_steps`` (the step's edges, paths and instance rows
  cascade), and a ``required_skill_id`` simply goes NULL (its FK is SET
  NULL).
- Deletes every private persona (its ``user_personas``,
  ``conversation_personas``, ``persona_servers``, ``persona_automations``
  and backup-entry rows cascade).
- Drops ``personas.owner_user_id`` and the per-owner name index, and
  recreates ``ix_personas_name_lower_unique`` without its ``WHERE owner IS
  NULL`` predicate (every persona is shared now).
- Adds ``skills.owner_user_id`` (FK ``users`` CASCADE) and
  ``skills.owner_persona_id`` (FK ``personas`` CASCADE), both NULL for a
  shared skill, both set for a personal one (CHECK
  ``ck_skills_owner_pair``), with a partial index on each.
- Two triggers keep "a personal skill never has a ``persona_skills`` row"
  DB-enforced (defence in depth): ``persona_skills`` rejects an INSERT/UPDATE
  whose skill has ``owner_user_id`` set, and ``skills`` rejects setting
  ``owner_user_id`` on a skill that already has ``persona_skills`` rows.

Downgrade restores the schema only: ``personas.owner_user_id`` and the old
indexes come back, ``skills.owner_*`` go. The deleted rows do not come back
(data loss is accepted).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0139"
down_revision = "0138"
branch_labels = None
depends_on = None

_SHARED_NAME_INDEX = "ix_personas_name_lower_unique"
_PRIVATE_NAME_INDEX = "ix_personas_owner_name_lower_unique"


def upgrade() -> None:
    # Skills offered by a private persona (the old personal-skill home).
    doomed = (
        "SELECT ps.skill_id FROM persona_skills ps "
        "JOIN personas p ON p.id = ps.persona_id "
        "WHERE p.owner_user_id IS NOT NULL"
    )
    # A step whose block pins a doomed skill cannot run; its block and the
    # step go (edges, paths and instance rows cascade from the step).
    op.execute(
        "DELETE FROM automation_steps WHERE block_id IN "
        f"(SELECT id FROM automation_blocks WHERE source_skill_id IN ({doomed}))"
    )
    op.execute(f"DELETE FROM automation_blocks WHERE source_skill_id IN ({doomed})")
    op.execute(f"DELETE FROM skills WHERE id IN ({doomed})")
    op.execute("DELETE FROM personas WHERE owner_user_id IS NOT NULL")

    op.drop_index(_PRIVATE_NAME_INDEX, table_name="personas")
    op.drop_index(_SHARED_NAME_INDEX, table_name="personas")
    op.drop_column("personas", "owner_user_id")
    op.create_index(
        _SHARED_NAME_INDEX,
        "personas",
        [sa.text("lower(btrim(name))")],
        unique=True,
    )

    op.add_column(
        "skills",
        sa.Column(
            "owner_user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE", name="fk_skills_owner_user_id"),
            nullable=True,
        ),
    )
    op.add_column(
        "skills",
        sa.Column(
            "owner_persona_id",
            UUID(as_uuid=True),
            sa.ForeignKey("personas.id", ondelete="CASCADE", name="fk_skills_owner_persona_id"),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "ck_skills_owner_pair", "skills", "(owner_user_id IS NULL) = (owner_persona_id IS NULL)"
    )
    op.create_index(
        "ix_skills_owner_user_id_personal",
        "skills",
        ["owner_user_id"],
        postgresql_where=sa.text("owner_user_id IS NOT NULL"),
    )
    op.create_index(
        "ix_skills_owner_persona_id_personal",
        "skills",
        ["owner_persona_id"],
        postgresql_where=sa.text("owner_persona_id IS NOT NULL"),
    )

    op.execute(
        """
        CREATE FUNCTION ck_persona_skills_not_personal() RETURNS trigger AS $$
        BEGIN
            IF EXISTS (SELECT 1 FROM skills WHERE id = NEW.skill_id
                       AND owner_user_id IS NOT NULL) THEN
                RAISE EXCEPTION 'a personal skill cannot be attached to a persona'
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        "CREATE TRIGGER trg_persona_skills_not_personal BEFORE INSERT OR UPDATE "
        "ON persona_skills FOR EACH ROW EXECUTE FUNCTION ck_persona_skills_not_personal()"
    )
    op.execute(
        """
        CREATE FUNCTION ck_skills_personal_unattached() RETURNS trigger AS $$
        BEGIN
            IF NEW.owner_user_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM persona_skills WHERE skill_id = NEW.id) THEN
                RAISE EXCEPTION 'a skill attached to a persona cannot become personal'
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        "CREATE TRIGGER trg_skills_personal_unattached BEFORE INSERT OR UPDATE "
        "ON skills FOR EACH ROW EXECUTE FUNCTION ck_skills_personal_unattached()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_skills_personal_unattached ON skills")
    op.execute("DROP FUNCTION ck_skills_personal_unattached()")
    op.execute("DROP TRIGGER trg_persona_skills_not_personal ON persona_skills")
    op.execute("DROP FUNCTION ck_persona_skills_not_personal()")
    # Personal skills have no pre-0139 home (their private persona is gone):
    # delete them rather than leave them as ownerless library skills.
    op.execute("DELETE FROM skills WHERE owner_user_id IS NOT NULL")
    op.drop_index("ix_skills_owner_persona_id_personal", table_name="skills")
    op.drop_index("ix_skills_owner_user_id_personal", table_name="skills")
    op.drop_constraint("ck_skills_owner_pair", "skills", type_="check")
    op.drop_column("skills", "owner_persona_id")
    op.drop_column("skills", "owner_user_id")

    op.add_column(
        "personas",
        sa.Column(
            "owner_user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE", name="fk_personas_owner_user_id"),
            nullable=True,
        ),
    )
    op.drop_index(_SHARED_NAME_INDEX, table_name="personas")
    op.create_index(
        _SHARED_NAME_INDEX,
        "personas",
        [sa.text("lower(btrim(name))")],
        unique=True,
        postgresql_where=sa.text("owner_user_id IS NULL"),
    )
    op.create_index(
        _PRIVATE_NAME_INDEX,
        "personas",
        ["owner_user_id", sa.text("lower(btrim(name))")],
        unique=True,
        postgresql_where=sa.text("owner_user_id IS NOT NULL"),
    )
