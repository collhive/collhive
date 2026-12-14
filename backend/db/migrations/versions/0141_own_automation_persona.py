"""An employee's own automation belongs to one persona.

Revision ID: 0141
Revises: 0140
Create Date: 2026-10-20

- Deletes every employee-own automation (``automations.user_id IS NOT
  NULL``) with its instance, steps, edges, paths, runs, run deliveries and
  webhook sidecars (existing own automations are
  dropped, not re-homed). The instance goes first —
  ``automation_instances.blueprint_id`` is RESTRICT; everything else hangs
  off the automation, instance or step by CASCADE. Admin blueprints
  (``user_id IS NULL``) and employees' instances of them are untouched;
  monitoring/delivery conversations survive (their FKs are SET NULL).
- Adds ``automations.persona_id`` (FK ``personas`` ON DELETE CASCADE) and
  CHECK ``ck_automations_persona_owner``: set iff ``user_id`` is set. A
  partial index serves the persona-delete cascade and the Running list.
- A personal-skill step references the skill DIRECTLY:
  ``automation_steps.personal_skill_id`` (FK ``skills`` ON DELETE SET NULL)
  plus ``personal_skill_deleted`` (true once that skill is gone — the
  marker that distinguishes a broken step from one with no personal skill).
  The step's ``block_id`` stays NOT NULL and names one generic system block
  (``source='personal_skill'``, created on first use by
  ``backend.services._own_automation_steps``): no per-skill block row ever
  exists, so no personal row can appear in an admin block list.
  ``ck_automation_blocks_source`` accepts the new source value.
- Triggers (defence in depth, the pattern):
  ``trg_automations_delete_own_instances`` removes the owner's instance of an
  own automation before the row goes, so the persona/user delete cascades are not
  stopped by the instance RESTRICT; ``trg_skills_mark_steps_deleted`` marks
  every step that references a personal skill being deleted
  (``personal_skill_deleted`` true, ``personal_skill_id`` NULL — in one
  UPDATE, as the CHECK requires; the FK's SET NULL is the backstop);
  ``trg_automation_steps_personal_skill`` refuses a step that references a
  personal skill its automation's owner does not own or that is not homed
  on its automation's persona (so an admin blueprint can never carry one).

Downgrade restores the schema only: the column, constraints, triggers and
the source value go; the deleted automations do not come back (data loss is
accepted). Steps of the personal-skill system block are deleted
and the system block with them, since the old schema cannot dispatch them.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0141"
down_revision = "0140"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "DELETE FROM automation_instances WHERE blueprint_id IN "
        "(SELECT id FROM automations WHERE user_id IS NOT NULL)"
    )
    op.execute("DELETE FROM automations WHERE user_id IS NOT NULL")

    op.add_column(
        "automations",
        sa.Column(
            "persona_id",
            UUID(as_uuid=True),
            sa.ForeignKey("personas.id", ondelete="CASCADE", name="fk_automations_persona_id"),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "ck_automations_persona_owner",
        "automations",
        "(user_id IS NULL) = (persona_id IS NULL)",
    )
    op.create_index(
        "ix_automations_persona_id_own",
        "automations",
        ["persona_id"],
        postgresql_where=sa.text("persona_id IS NOT NULL"),
    )

    op.add_column(
        "automation_steps",
        sa.Column(
            "personal_skill_id",
            UUID(as_uuid=True),
            sa.ForeignKey(
                "skills.id", ondelete="SET NULL", name="fk_automation_steps_personal_skill_id"
            ),
            nullable=True,
        ),
    )
    op.add_column(
        "automation_steps",
        sa.Column(
            "personal_skill_deleted",
            sa.Boolean,
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_check_constraint(
        "ck_automation_steps_personal_skill_state",
        "automation_steps",
        "NOT (personal_skill_id IS NOT NULL AND personal_skill_deleted)",
    )
    op.create_index(
        "ix_automation_steps_personal_skill_id",
        "automation_steps",
        ["personal_skill_id"],
        postgresql_where=sa.text("personal_skill_id IS NOT NULL"),
    )

    op.drop_constraint("ck_automation_blocks_source", "automation_blocks", type_="check")
    op.create_check_constraint(
        "ck_automation_blocks_source",
        "automation_blocks",
        "source IS NULL OR source IN ('library_skill', 'free_prompt', 'personal_skill')",
    )

    # 'unrestricted' (no automation ceiling) is the personal-skill block's
    # level only: it follows chat's write rules (decision 2026-10-20).
    op.drop_constraint("ck_automation_blocks_max_autonomy", "automation_blocks", type_="check")
    op.create_check_constraint(
        "ck_automation_blocks_max_autonomy",
        "automation_blocks",
        "max_autonomy IS NULL OR max_autonomy IN ('read_only', 'unrestricted')",
    )
    op.create_check_constraint(
        "ck_automation_blocks_unrestricted_autonomy",
        "automation_blocks",
        "max_autonomy IS DISTINCT FROM 'unrestricted' "
        "OR id = '00000000-0000-4000-8000-0000000858a1'::uuid",
    )
    op.create_check_constraint(
        "ck_automation_blocks_personal_skill_source",
        "automation_blocks",
        "source IS DISTINCT FROM 'personal_skill' "
        "OR id = '00000000-0000-4000-8000-0000000858a1'::uuid",
    )

    op.execute(
        """
        CREATE FUNCTION ck_automations_delete_own_instances() RETURNS trigger AS $$
        BEGIN
            DELETE FROM automation_instances
            WHERE blueprint_id = OLD.id AND user_id = OLD.user_id;
            RETURN OLD;
        END $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        "CREATE TRIGGER trg_automations_delete_own_instances BEFORE DELETE ON automations "
        "FOR EACH ROW WHEN (OLD.user_id IS NOT NULL) "
        "EXECUTE FUNCTION ck_automations_delete_own_instances()"
    )
    op.execute(
        """
        CREATE FUNCTION ck_skills_mark_steps_deleted() RETURNS trigger AS $$
        BEGIN
            UPDATE automation_steps
            SET personal_skill_deleted = true, personal_skill_id = NULL
            WHERE personal_skill_id = OLD.id
              AND EXISTS (SELECT 1 FROM automations a
                          WHERE a.id = automation_steps.automation_id);
            RETURN OLD;
        END $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        "CREATE TRIGGER trg_skills_mark_steps_deleted BEFORE DELETE ON skills "
        "FOR EACH ROW WHEN (OLD.owner_user_id IS NOT NULL) "
        "EXECUTE FUNCTION ck_skills_mark_steps_deleted()"
    )
    op.execute(
        """
        CREATE FUNCTION ck_automation_steps_personal_skill() RETURNS trigger AS $$
        BEGIN
            IF NEW.personal_skill_id IS NOT NULL AND (
                TG_OP = 'INSERT' OR OLD.personal_skill_id IS DISTINCT FROM NEW.personal_skill_id
            ) THEN
                IF NOT EXISTS (
                    SELECT 1 FROM automations a JOIN skills s ON s.id = NEW.personal_skill_id
                    WHERE a.id = NEW.automation_id
                      AND a.user_id IS NOT NULL
                      AND s.owner_user_id = a.user_id
                      AND s.owner_persona_id = a.persona_id
                ) THEN
                    RAISE EXCEPTION
                        'a personal skill step needs its owner''s automation on the skill''s persona'
                        USING ERRCODE = 'check_violation';
                END IF;
            END IF;
            RETURN NEW;
        END $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        "CREATE TRIGGER trg_automation_steps_personal_skill BEFORE INSERT OR UPDATE "
        "ON automation_steps FOR EACH ROW EXECUTE FUNCTION ck_automation_steps_personal_skill()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_automation_steps_personal_skill ON automation_steps")
    op.execute("DROP FUNCTION ck_automation_steps_personal_skill()")
    op.execute("DROP TRIGGER trg_skills_mark_steps_deleted ON skills")
    op.execute("DROP FUNCTION ck_skills_mark_steps_deleted()")
    op.execute("DROP TRIGGER trg_automations_delete_own_instances ON automations")
    op.execute("DROP FUNCTION ck_automations_delete_own_instances()")

    # The old schema cannot dispatch a personal-skill step: its steps and the
    # generic system block go (the block is RESTRICTed by its steps).
    op.execute(
        "DELETE FROM automation_steps WHERE block_id IN "
        "(SELECT id FROM automation_blocks WHERE source = 'personal_skill')"
    )
    op.execute("DELETE FROM automation_blocks WHERE source = 'personal_skill'")
    op.drop_constraint(
        "ck_automation_blocks_personal_skill_source", "automation_blocks", type_="check"
    )
    op.drop_constraint(
        "ck_automation_blocks_unrestricted_autonomy", "automation_blocks", type_="check"
    )
    op.drop_constraint("ck_automation_blocks_max_autonomy", "automation_blocks", type_="check")
    op.create_check_constraint(
        "ck_automation_blocks_max_autonomy",
        "automation_blocks",
        "max_autonomy IS NULL OR max_autonomy IN ('read_only')",
    )
    op.drop_constraint("ck_automation_blocks_source", "automation_blocks", type_="check")
    op.create_check_constraint(
        "ck_automation_blocks_source",
        "automation_blocks",
        "source IS NULL OR source IN ('library_skill', 'free_prompt')",
    )

    op.drop_index("ix_automation_steps_personal_skill_id", table_name="automation_steps")
    op.drop_constraint(
        "ck_automation_steps_personal_skill_state", "automation_steps", type_="check"
    )
    op.drop_column("automation_steps", "personal_skill_deleted")
    op.drop_column("automation_steps", "personal_skill_id")

    op.drop_index("ix_automations_persona_id_own", table_name="automations")
    op.drop_constraint("ck_automations_persona_owner", "automations", type_="check")
    op.drop_column("automations", "persona_id")
