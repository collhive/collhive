"""Constrain automation_steps.output_key to the reference grammar.

Revision ID: 0077
Revises: 0076
Create Date: 2026-08-14

``output_key`` (added in 0076) is the variable-namespace handle a step's output
is referenced by — ``{output_key.path}`` tokens resolved by
``backend/automations/variables.py``. That resolver's grammar only accepts
roots matching ``[A-Za-z0-9_]+``, and treats ``trigger``/``each`` as reserved
roots. Nothing writes ``output_key`` yet (the composer write path comes later), but
the column was unconstrained ``Text`` — so a non-slug key that ever reached the
graph would fail SILENTLY: a hyphen/space key makes ``{key.x}`` unparseable
(validation reports nothing → dead ref), and a dotted key is misclassified as
``unknown_reference`` even from a real ancestor.

This CHECK closes that divergence structurally so the namespace handle and the
reference grammar can never drift:
``output_key`` is either NULL, or a ``[A-Za-z0-9_]+`` slug that is not one of the
reserved roots.

Reversible: downgrade drops the CHECK. Clean regardless of data (the CHECK is
only added, and no existing row can violate it since nothing writes the column
yet).
"""

from alembic import op

revision = "0077"
down_revision = "0076"
branch_labels = None
depends_on = None

_STEPS = "automation_steps"
_CHECK = "ck_automation_steps_output_key_slug"
_EXPR = (
    "output_key IS NULL OR "
    "(output_key ~ '^[A-Za-z0-9_]+$' AND output_key NOT IN ('trigger', 'each'))"
)


def upgrade() -> None:
    op.create_check_constraint(_CHECK, _STEPS, _EXPR)


def downgrade() -> None:
    op.drop_constraint(_CHECK, _STEPS, type_="check")
