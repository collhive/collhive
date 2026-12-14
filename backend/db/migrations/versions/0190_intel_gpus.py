"""Intel GPUs for GPU sandboxes.

Revision ID: 0190
Revises: 0189
Create Date: 2026-11-10

``execution_environments.gpu``'s value check gains ``intel`` (``none | any | nvidia | amd |
intel``). Nothing else changes, and every existing row keeps its value.

Downgrade refuses while an environment asks for ``intel`` (the old check could not hold it) or a
runner's stored GPU report (``sandbox_runners.gpus``) lists an Intel GPU (the older response model
rejects the vendor); otherwise it restores the previous check. The value sets are frozen here
as literals, never imported.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0190"
down_revision = "0189"
branch_labels = None
depends_on = None

_ENVIRONMENTS = "execution_environments"
_CHECK = "ck_execution_environments_gpu"
_BEFORE = "'none', 'any', 'nvidia', 'amd'"
_AFTER = "'none', 'any', 'nvidia', 'amd', 'intel'"


def upgrade() -> None:
    op.drop_constraint(_CHECK, _ENVIRONMENTS, type_="check")
    op.create_check_constraint(_CHECK, _ENVIRONMENTS, f"gpu IN ({_AFTER})")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(
        sa.text(
            "SELECT 1 FROM execution_environments WHERE gpu = 'intel' "
            "UNION ALL SELECT 1 FROM sandbox_runners, jsonb_array_elements(gpus) AS g "
            "WHERE g->>'vendor' = 'intel' LIMIT 1"
        )
    ).first():
        raise RuntimeError(
            "Cannot downgrade 0190 while an environment asks for an Intel GPU or a runner's "
            "stored GPU report lists one (the older code cannot read it): set those environments "
            "to another GPU setting, remove the `intel:` entry from SANDBOX_RUNNER_GPUS on the "
            "runner, restart it and use Check now on the Sandbox runners page."
        )
    op.drop_constraint(_CHECK, _ENVIRONMENTS, type_="check")
    op.create_check_constraint(_CHECK, _ENVIRONMENTS, f"gpu IN ({_BEFORE})")
