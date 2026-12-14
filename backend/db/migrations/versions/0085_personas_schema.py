"""personas + persona_skills: a first-class, many-to-many-capable persona schema
(additive only, no routing/RBAC change).

Revision ID: 0085
Revises: 0084
Create Date: 2026-08-31

The keystone decision (maintainer, 2026-08-31): personas
become a first-class entity with a ``persona_skills`` join, because a skill
must be able to attach to N personas (the admin design requires it — "Prep
account brief ... also in Finance"; detaching "removes the skill from this
persona only — it stays in the library and in any other persona using it").
A single ``skills.group_id`` FK cannot express that.

This migration is the **schema, additive** half. It does NOT touch
routing or RBAC: ``skills.group_id`` stays NOT NULL and stays the ONLY
column the Supervisor's routing and ``check_group_access``/
``check_skill_access`` read (see ``backend/agents/supervisor.py``,
``backend/rbac/enforce.py``). A skill attached to a SECOND persona by a
FUTURE slice (the admin UI) is, until a later re-key slice, an
authoring/display reference only — at runtime it still routes and is
RBAC-gated under its single ``group_id``. See ``ARCHITECTURE.md``'s
"Personas" note.

New tables
----------

``personas`` — one row per persona. Promoted 1:1 from ``skill_groups`` (a
persona today literally IS a promoted group; ``skill_group_id`` is UNIQUE so
that stays true after this migration):

  id                UUID PK
  skill_group_id    UUID NOT NULL UNIQUE, FK -> skill_groups.id ON DELETE CASCADE
  name              TEXT NOT NULL
  description       TEXT NULL
  icon_url          TEXT NULL
  model_id          UUID NULL, FK -> llm_models.id ON DELETE SET NULL
  backup_model_id   UUID NULL, FK -> llm_models.id ON DELETE SET NULL
  created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
  updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()

``persona_skills`` — an ATTACHMENT join (not ownership): a skill can attach
to many personas, and a persona can have many skills attached.

  id           UUID PK
  persona_id   UUID NOT NULL, FK -> personas.id ON DELETE CASCADE
  skill_id     UUID NOT NULL, FK -> skills.id ON DELETE CASCADE
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
  UNIQUE(persona_id, skill_id)

Design decisions
-----------------
- **``personas.skill_group_id`` ON DELETE CASCADE.** Nothing but this
  migration writes a ``personas`` row yet (there is no admin surface for
  personas), so a persona has no independent existence to protect: if its
  source group is deleted, the promoted persona (and, via
  ``persona_skills``' own CASCADE, its attachments) go with it rather than
  being left dangling. The admin persona-management surface is what will
  need to reconsider this once personas can be edited/deleted directly and
  independently of their source group.
- **``persona_skills`` both FKs CASCADE** — mirrors ``skill_tools.skill_id``
  ON DELETE CASCADE (migration 0081): an attachment is owned by neither
  side alone, and deleting either the persona or the skill removes the
  attachment row, never leaves an orphan.
- **``UNIQUE(persona_id, skill_id)``** rejects attaching the SAME skill to
  the SAME persona twice; it does NOT limit how many DIFFERENT personas one
  skill attaches to — that many-to-many capability is the entire point of
  this change, even though the backfill below only ever populates the
  1:1-per-skill case that exists today.
- **``model_id``/``backup_model_id`` ON DELETE SET NULL** — mirrors
  ``skill_groups.subagent_model_id``/``subagent_backup_model_id``'s own
  posture (see ``configuration.py``): a deleted model silently clears the
  persona's assignment rather than blocking the model delete or cascading
  into deleting the persona.

Backfill
--------
Two passes, both idempotent ``INSERT ... SELECT ... WHERE NOT EXISTS``
(same idiom as migration 0081's ``skill_tools`` backfill):

1. **One persona per existing ``skill_group``.** ``name`` is
   ``COALESCE(persona_name, name)`` — a group's employee-facing
   ``persona_name`` when set, else the group's own internal ``name`` (every
   group has one, NOT NULL) — so every promoted persona gets a non-NULL
   name with no guessing. ``description``/``icon_url`` copy
   ``persona_description``/``persona_icon_url`` verbatim (NULL stays
   NULL — nothing to fall back to). ``model_id``/``backup_model_id`` copy
   ``subagent_model_id``/``subagent_backup_model_id`` verbatim.
2. **One ``persona_skills`` row per existing skill**, attaching it to the
   persona promoted from that skill's CURRENT ``group_id``. Since pass 1
   guarantees every group has exactly one persona before pass 2 runs, this
   join always resolves — a skill's group cannot fail to have a matching
   persona row (``skills.group_id`` has been NOT NULL with an
   ``ON DELETE RESTRICT`` FK to ``skill_groups`` since migration 0001, so
   every skill's group reference is guaranteed to resolve, and pass 1 just
   created a persona for every group that exists). Net effect: today's 1:1
   skill -> group is reproduced exactly as skill -> persona, on a table
   that is now many-to-many capable from this point forward.

Downgrade — lossy by design, not round-tripping
------------------------------------------------
Drops ``persona_skills`` then ``personas`` (FK order). This is a ONE-WAY
promotion, not a round-trip: ``skill_groups``/``skills`` are completely
untouched by ``upgrade()`` (nothing here reads them destructively, nothing
here writes to them), so downgrade needs no data migration back onto
them — it just removes the two new tables and everything backfilled into
them. Consistent with the established "schema round-trips, data
may not" posture (see migrations 0083/0084's downgrade sections) — here the
posture is even simpler, since there is no historical column being
resurrected, only new tables being dropped. Verified up -> down -> up
clean.
"""

import logging

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0085"
down_revision = "0084"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_SKILL_GROUPS = "skill_groups"
_SKILLS = "skills"
_PERSONAS = "personas"
_PERSONA_SKILLS = "persona_skills"

_FK_PERSONAS_SKILL_GROUP = "fk_personas_skill_group_id"
_FK_PERSONAS_MODEL = "fk_personas_model_id"
_FK_PERSONAS_BACKUP_MODEL = "fk_personas_backup_model_id"
_UQ_PERSONAS_SKILL_GROUP = "uq_personas_skill_group_id"

_FK_PERSONA_SKILLS_PERSONA = "fk_persona_skills_persona_id"
_FK_PERSONA_SKILLS_SKILL = "fk_persona_skills_skill_id"
_UQ_PERSONA_SKILLS_PERSONA_SKILL = "uq_persona_skills_persona_skill"


def upgrade() -> None:
    conn = op.get_bind()

    op.create_table(
        _PERSONAS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "skill_group_id",
            UUID(as_uuid=True),
            sa.ForeignKey("skill_groups.id", ondelete="CASCADE", name=_FK_PERSONAS_SKILL_GROUP),
            nullable=False,
        ),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("icon_url", sa.Text, nullable=True),
        sa.Column(
            "model_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id", ondelete="SET NULL", name=_FK_PERSONAS_MODEL),
            nullable=True,
        ),
        sa.Column(
            "backup_model_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id", ondelete="SET NULL", name=_FK_PERSONAS_BACKUP_MODEL),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("skill_group_id", name=_UQ_PERSONAS_SKILL_GROUP),
    )

    op.create_table(
        _PERSONA_SKILLS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "persona_id",
            UUID(as_uuid=True),
            sa.ForeignKey("personas.id", ondelete="CASCADE", name=_FK_PERSONA_SKILLS_PERSONA),
            nullable=False,
        ),
        sa.Column(
            "skill_id",
            UUID(as_uuid=True),
            sa.ForeignKey("skills.id", ondelete="CASCADE", name=_FK_PERSONA_SKILLS_SKILL),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("persona_id", "skill_id", name=_UQ_PERSONA_SKILLS_PERSONA_SKILL),
    )

    personas_created, skills_attached = _backfill(conn)
    logger.warning(
        "personas backfill: created %s persona row(s) (one per pre-existing "
        "skill_group) and %s persona_skills row(s) (one per pre-existing skill, "
        "attached to the persona promoted from that skill's current group_id).",
        personas_created,
        skills_attached,
    )


def _backfill(conn: sa.engine.Connection) -> tuple[int, int]:
    """Backfill personas (one per skill_group) then persona_skills (one per
    skill). Returns (personas_created, skills_attached). Exposed as a
    standalone function (mirrors migration 0081's ``_backfill_skill_tools``
    precedent) so tests can invoke it directly to verify idempotency without
    going through alembic's revision bookkeeping."""
    personas_result = conn.execute(
        sa.text(
            f"""
            INSERT INTO {_PERSONAS}
                (id, skill_group_id, name, description, icon_url, model_id,
                 backup_model_id, created_at, updated_at)
            SELECT
                gen_random_uuid(),
                sg.id,
                COALESCE(sg.persona_name, sg.name),
                sg.persona_description,
                sg.persona_icon_url,
                sg.subagent_model_id,
                sg.subagent_backup_model_id,
                now(),
                now()
            FROM {_SKILL_GROUPS} sg
            WHERE NOT EXISTS (
                SELECT 1 FROM {_PERSONAS} p WHERE p.skill_group_id = sg.id
            )
            RETURNING id
            """
        )
    )
    personas_created = personas_result.rowcount

    persona_skills_result = conn.execute(
        sa.text(
            f"""
            INSERT INTO {_PERSONA_SKILLS} (id, persona_id, skill_id, created_at)
            SELECT gen_random_uuid(), p.id, s.id, now()
            FROM {_SKILLS} s
            JOIN {_PERSONAS} p ON p.skill_group_id = s.group_id
            WHERE NOT EXISTS (
                SELECT 1 FROM {_PERSONA_SKILLS} ps
                WHERE ps.persona_id = p.id AND ps.skill_id = s.id
            )
            RETURNING id
            """
        )
    )
    skills_attached = persona_skills_result.rowcount

    return personas_created, skills_attached


def downgrade() -> None:
    op.drop_table(_PERSONA_SKILLS)
    op.drop_table(_PERSONAS)
