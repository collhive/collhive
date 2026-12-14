"""Promote delivery to a first-class automation_blocks.kind.

Revision ID: 0069
Revises: 0068
Create Date: 2026-07-30

PURE TAXONOMY REFACTOR + DATA MIGRATION. No behavior change, no new
user-facing feature — see backend/automations/runner.py (updated in the
same change) for the code-side preservation of run behavior.

Motivation:
delivery was shoehorned as ``kind='action', subtype='delivery'``, and its
steps used ``role='action'`` because ``StepRole`` had no ``delivery`` value.
This meant a ``kind=action`` block picker (the compose-modal Action
dropdown) listed the delivery block as a selectable *action* — picking it
yielded an automation with two delivery steps and no AI step. The real
pipeline is trigger -> condition -> action -> delivery (four stages);
delivery is a stage, not a flavor of action. Promoting it structurally
fixes the dropdown bug for free (a ``kind=action`` list no longer contains
anything kind=delivery — no special-case filter needed).

Changes (order matters — each step must not transiently violate a CHECK):
  1. Drop ``ck_automation_blocks_kind_subtype`` (migration 0066's version)
     so the data re-tag in step 4 isn't blocked by the OLD pair CHECK.
  2. Widen ``ck_automation_blocks_kind`` to allow ``'delivery'`` (migration
     0055's version only allowed trigger/condition/action).
  3. Widen ``ck_automation_steps_role`` to allow ``'delivery'`` (same).
  4. Data re-tag (single-statement UPDATEs, blocks before steps — the step
     re-tag identifies rows by the now-re-tagged block's kind):
       automation_blocks: kind='action',subtype='delivery'
                        -> kind='delivery',subtype='chat'
       automation_steps:  role='action' (for a step whose block is now
                           kind='delivery') -> role='delivery'
  5. Recreate ``ck_automation_blocks_kind_subtype`` with the NEW valid set:
       trigger  -> scheduled, webhook   (unchanged)
       action   -> ai_step              (delivery removed)
       delivery -> chat                 (new)
       condition -> (no subtype — stays RESERVED, unbuilt on purpose)

Reversible: downgrade re-tags the data back (steps before blocks — the
step re-tag identifies rows by the still-kind='delivery' block, so it must
run BEFORE the block re-tag flips kind back to 'action'), then narrows the
three CHECKs back to their exact pre-0069 text. up -> down -> up is clean
and the data round-trips (verified in
backend/tests/contracts/test_migrations_part*.py).

See backend.db.constants.AUTOMATION_BLOCK_VALID_SUBTYPES /
AutomationBlockKind / StepRole for the single source of truth this
migration mirrors, and backend/db/models/automations.py for the matching
ORM CheckConstraint text.
"""

from alembic import op

revision = "0069"
down_revision = "0068"
branch_labels = None
depends_on = None

_BLOCKS = "automation_blocks"
_STEPS = "automation_steps"

_KIND_SUBTYPE_CONSTRAINT = "ck_automation_blocks_kind_subtype"
_KIND_CONSTRAINT = "ck_automation_blocks_kind"
_ROLE_CONSTRAINT = "ck_automation_steps_role"

_OLD_KIND_SUBTYPE_EXPR = (
    "(kind = 'trigger' AND subtype IN ('scheduled', 'webhook')) "
    "OR (kind = 'action' AND subtype IN ('ai_step', 'delivery'))"
)
_NEW_KIND_SUBTYPE_EXPR = (
    "(kind = 'trigger' AND subtype IN ('scheduled', 'webhook')) "
    "OR (kind = 'action' AND subtype IN ('ai_step')) "
    "OR (kind = 'delivery' AND subtype IN ('chat'))"
)

_OLD_KIND_EXPR = "kind IN ('trigger', 'condition', 'action')"
_NEW_KIND_EXPR = "kind IN ('trigger', 'condition', 'action', 'delivery')"

_OLD_ROLE_EXPR = "role IN ('trigger', 'condition', 'action')"
_NEW_ROLE_EXPR = "role IN ('trigger', 'condition', 'action', 'delivery')"


def upgrade() -> None:
    # 1. Drop the pair CHECK so the data re-tag below isn't blocked by it.
    op.drop_constraint(_KIND_SUBTYPE_CONSTRAINT, _BLOCKS, type_="check")

    # 2. Widen kind + 3. widen role to admit 'delivery'.
    op.drop_constraint(_KIND_CONSTRAINT, _BLOCKS, type_="check")
    op.create_check_constraint(_KIND_CONSTRAINT, _BLOCKS, _NEW_KIND_EXPR)

    op.drop_constraint(_ROLE_CONSTRAINT, _STEPS, type_="check")
    op.create_check_constraint(_ROLE_CONSTRAINT, _STEPS, _NEW_ROLE_EXPR)

    # 4. Data re-tag — blocks first, then steps (steps identify by the
    # now-re-tagged block's kind).
    op.execute(
        "UPDATE automation_blocks SET kind = 'delivery', subtype = 'chat' "
        "WHERE kind = 'action' AND subtype = 'delivery'"
    )
    op.execute(
        "UPDATE automation_steps SET role = 'delivery' "
        "WHERE block_id IN (SELECT id FROM automation_blocks WHERE kind = 'delivery')"
    )

    # 5. Recreate the pair CHECK with the new valid set.
    op.create_check_constraint(_KIND_SUBTYPE_CONSTRAINT, _BLOCKS, _NEW_KIND_SUBTYPE_EXPR)


def downgrade() -> None:
    # Reverse of upgrade — narrow the pair CHECK first (matches upgrade's
    # "drop before re-tag" discipline), re-tag data (steps before blocks —
    # steps identify rows by the still-kind='delivery' block), then narrow
    # kind + role back.
    op.drop_constraint(_KIND_SUBTYPE_CONSTRAINT, _BLOCKS, type_="check")

    op.execute(
        "UPDATE automation_steps SET role = 'action' "
        "WHERE block_id IN (SELECT id FROM automation_blocks WHERE kind = 'delivery')"
    )
    op.execute(
        "UPDATE automation_blocks SET kind = 'action', subtype = 'delivery' "
        "WHERE kind = 'delivery' AND subtype = 'chat'"
    )

    op.drop_constraint(_ROLE_CONSTRAINT, _STEPS, type_="check")
    op.create_check_constraint(_ROLE_CONSTRAINT, _STEPS, _OLD_ROLE_EXPR)

    op.drop_constraint(_KIND_CONSTRAINT, _BLOCKS, type_="check")
    op.create_check_constraint(_KIND_CONSTRAINT, _BLOCKS, _OLD_KIND_EXPR)

    op.create_check_constraint(_KIND_SUBTYPE_CONSTRAINT, _BLOCKS, _OLD_KIND_SUBTYPE_EXPR)
