"""Drop skill groups; private personas replace personal skills.

Revision ID: 0108
Revises: 0107
Create Date: 2026-09-24

Breaking by design, no backfill owed beyond the one data step below
(maintainer, 2026-09-23). Routing runs among the selected personas'
``persona_skills`` and access is persona connections filtered by the
security profile; the skill group only still carried a persona's enabled
flag and a model fallback, and ``skills.group_id``/``skills.owner_user_id``
/``skills.role_grant_opt_in`` were unread or read only for those. The
seed's personas were created 1:1 with groups, so nothing moves: a skill
whose group had no persona and that no persona offers stays in the
library, unreachable until an admin attaches it to a persona.

Upgrade:

1. ``personas.enabled BOOLEAN NOT NULL DEFAULT true`` is added and copied
   from the persona's backing group's ``enabled`` (the persona's own flag
   now; the routing and access predicates read it).
2. ``personas.owner_user_id`` (nullable, FK ``users`` ON DELETE CASCADE)
   is added: NULL is a shared persona, set is a **private persona** owned
   by that user (decision, 2026-09-23). Name
   uniqueness splits in two: ``ix_personas_name_lower_unique`` is
   recreated restricted to ``owner_user_id IS NULL`` (shared personas stay
   unique by ``lower(btrim(name))`` across the table), and
   ``ix_personas_owner_name_lower_unique`` on ``(owner_user_id,
   lower(btrim(name)))`` WHERE ``owner_user_id IS NOT NULL`` makes a
   private persona's name unique per owner only — two users may both have
   one called "My skills".
3. ``personas.skill_group_id`` is dropped (its unique constraint and FK go
   with it).
4. **The data step — personal skills become private personas.** For every
   user owning at least one personal skill (``skills.owner_user_id``), one
   private persona named ``My skills`` is created, owned by and connected
   to (``user_personas``) that user. Its model and backup model are taken
   from the shared persona the user taught the skill under (the first by
   attachment time), else from the skill's group, else (model only) the
   workspace's Supervisor model — the fallback the runtime path uses too,
   and the one a re-upgrade after a downgrade needs. Each personal skill is
   then detached from every other persona (it used to be offered by the
   shared persona it was taught under, reachable by its owner only through
   the owner term this change removes — left attached it would reach every
   user connected to that persona) and attached to its owner's private
   persona instead. The number of personas created is printed.
5. ``skills.owner_user_id`` (and its partial index), ``skills.group_id``,
   ``skills.role_grant_opt_in`` (unread) and the ``skill_groups``
   table — with its cosmetic ``persona_name``/``persona_icon_url``/
   ``persona_description`` columns — are dropped.

Downgrade recreates ``skill_groups`` EMPTY with its pre-0108 shape and the
three ``skills`` columns (``group_id`` and ``personas.skill_group_id``
nullable: with no groups to point at, the pre-0108 NOT NULL cannot hold;
``role_grant_opt_in`` back to NOT NULL DEFAULT false). It reverses the
data step — every skill a private persona offers gets that persona's
owner as ``skills.owner_user_id`` — then deletes every private persona
(their ``persona_skills``/``user_personas``/``conversation_personas`` rows
cascade), restores the table-wide name index and drops
``personas.owner_user_id`` and ``personas.enabled``. The groups the
pre-0108 code expects are not recreated; that code needs them re-made by
hand.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0108"
down_revision = "0107"
branch_labels = None
depends_on = None

# The name every migrated private persona gets — the same name
# ``backend.services.personal_skills`` gives one it creates (a literal,
# not an import: a migration must not depend on today's code).
_PRIVATE_PERSONA_NAME = "My skills"
_SHARED_NAME_INDEX = "ix_personas_name_lower_unique"
_PRIVATE_NAME_INDEX = "ix_personas_owner_name_lower_unique"


def _personal_skills_to_private_personas(bind) -> None:
    """Step 4 of the module docstring. Runs while ``skills.group_id``,
    ``skills.owner_user_id`` and ``skill_groups`` still exist."""
    created = bind.execute(
        sa.text(
            """
            INSERT INTO personas (id, name, owner_user_id, model_id, backup_model_id, enabled)
            SELECT gen_random_uuid(), :name, owner_user_id, model_id, backup_model_id, true
            FROM (
                SELECT DISTINCT ON (s.owner_user_id)
                    s.owner_user_id,
                    COALESCE(
                        p.model_id,
                        sg.subagent_model_id,
                        (SELECT supervisor_model_id FROM system_config WHERE id = 1)
                    ) AS model_id,
                    COALESCE(p.backup_model_id, sg.subagent_backup_model_id) AS backup_model_id
                FROM skills s
                LEFT JOIN skill_groups sg ON sg.id = s.group_id
                LEFT JOIN persona_skills ps ON ps.skill_id = s.id
                LEFT JOIN personas p ON p.id = ps.persona_id AND p.owner_user_id IS NULL
                WHERE s.owner_user_id IS NOT NULL
                ORDER BY s.owner_user_id, (p.id IS NULL), ps.created_at, s.created_at, s.id
            ) AS owners
            """
        ),
        {"name": _PRIVATE_PERSONA_NAME},
    ).rowcount
    op.execute(
        "DELETE FROM persona_skills ps USING skills s "
        "WHERE s.id = ps.skill_id AND s.owner_user_id IS NOT NULL"
    )
    op.execute(
        "INSERT INTO persona_skills (id, persona_id, skill_id) "
        "SELECT gen_random_uuid(), p.id, s.id FROM skills s "
        "JOIN personas p ON p.owner_user_id = s.owner_user_id "
        "WHERE s.owner_user_id IS NOT NULL"
    )
    op.execute(
        "INSERT INTO user_personas (id, user_id, persona_id) "
        "SELECT gen_random_uuid(), p.owner_user_id, p.id FROM personas p "
        "WHERE p.owner_user_id IS NOT NULL "
        "ON CONFLICT ON CONSTRAINT uq_user_personas_user_persona DO NOTHING"
    )
    if created:
        print(
            f"Migration 0108: moved personal skills into {created} private "
            f"'{_PRIVATE_PERSONA_NAME}' persona(s), one per owner.",
            flush=True,
        )


def upgrade() -> None:
    bind = op.get_bind()

    op.add_column(
        "personas",
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.execute(
        "UPDATE personas SET enabled = sg.enabled FROM skill_groups sg "
        "WHERE sg.id = personas.skill_group_id"
    )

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

    op.drop_column("personas", "skill_group_id")

    _personal_skills_to_private_personas(bind)

    op.drop_index("ix_skills_owner_user_id_personal", table_name="skills")
    op.drop_column("skills", "owner_user_id")
    op.drop_column("skills", "role_grant_opt_in")
    op.drop_column("skills", "group_id")
    op.drop_table("skill_groups")


def downgrade() -> None:
    op.create_table(
        "skill_groups",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False, unique=True),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column(
            "subagent_model_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id"),
            nullable=False,
        ),
        sa.Column("subagent_model_updated_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("persona_name", sa.Text(), nullable=True),
        sa.Column("persona_icon_url", sa.Text(), nullable=True),
        sa.Column("persona_description", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("routing_description", sa.Text(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "subagent_backup_model_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )

    op.add_column(
        "skills",
        sa.Column(
            "group_id",
            UUID(as_uuid=True),
            sa.ForeignKey("skill_groups.id", name="skills_group_id_fkey"),
            nullable=True,
        ),
    )
    op.add_column(
        "skills",
        sa.Column(
            "role_grant_opt_in", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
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
    op.create_index(
        "ix_skills_owner_user_id_personal",
        "skills",
        ["owner_user_id"],
        postgresql_where=sa.text("owner_user_id IS NOT NULL"),
    )

    # Reverse the data step: a skill a private persona offers is its
    # owner's personal skill again.
    op.execute(
        "UPDATE skills SET owner_user_id = p.owner_user_id "
        "FROM persona_skills ps JOIN personas p ON p.id = ps.persona_id "
        "WHERE ps.skill_id = skills.id AND p.owner_user_id IS NOT NULL"
    )
    op.execute("DELETE FROM personas WHERE owner_user_id IS NOT NULL")

    op.drop_index(_PRIVATE_NAME_INDEX, table_name="personas")
    op.drop_index(_SHARED_NAME_INDEX, table_name="personas")
    op.create_index(_SHARED_NAME_INDEX, "personas", [sa.text("lower(btrim(name))")], unique=True)

    op.add_column(
        "personas",
        sa.Column(
            "skill_group_id",
            UUID(as_uuid=True),
            sa.ForeignKey("skill_groups.id", ondelete="CASCADE", name="fk_personas_skill_group_id"),
            nullable=True,
        ),
    )
    op.create_unique_constraint("uq_personas_skill_group_id", "personas", ["skill_group_id"])
    op.drop_column("personas", "owner_user_id")
    op.drop_column("personas", "enabled")
