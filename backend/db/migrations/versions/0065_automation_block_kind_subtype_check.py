"""Kind-aware CHECK constraint on automation_blocks.subtype.

Revision ID: 0065
Revises: 0064
Create Date: 2026-07-23

Changes:
  Adds ``ck_automation_blocks_kind_subtype`` — a kind-aware CHECK enforcing
  that ``subtype`` is one of the concrete, currently-BUILT values for its
  ``kind``:

    kind='trigger'   -> subtype IN ('scheduled')
    kind='action'    -> subtype IN ('ai_step', 'delivery')
    kind='condition' -> (no valid subtype yet; a condition block cannot be
                         created until a condition subtype is implemented and
                         extends this CHECK — that is the correct behaviour,
                         not a bug)

Why: ``subtype`` was previously validated only "not empty" at the application
layer (backend/api/admin/automation_blocks.py) — a free-form string with no
DB-layer enforcement. The runner's step loop
(backend/automations/runner.py) branches on subtype with no ``else``, so an
unrecognised value silently no-op'd instead of failing loudly. This migration
adds the DB half of closing that gap (foundational cleanup ahead of the trigger/condition work,
which will add trigger/condition subtypes that are security-sensitive and
must not be reachable by a typo). The Pydantic API validator and the runner's
now-loud failure on an unhandled subtype are code-layer changes shipped in
the same change; see ``backend.db.constants.AUTOMATION_BLOCK_VALID_SUBTYPES``
for the single source of truth those consult.

The three existing seeded rows (trigger/scheduled, action/ai_step,
action/delivery) all satisfy this CHECK — verified before writing this
migration.

Reversible: downgrade drops the constraint.
"""

from alembic import op

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None

_TABLE = "automation_blocks"
_CONSTRAINT = "ck_automation_blocks_kind_subtype"
_CHECK_EXPR = (
    "(kind = 'trigger' AND subtype IN ('scheduled')) "
    "OR (kind = 'action' AND subtype IN ('ai_step', 'delivery'))"
)


def upgrade() -> None:
    op.create_check_constraint(_CONSTRAINT, _TABLE, _CHECK_EXPR)


def downgrade() -> None:
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
