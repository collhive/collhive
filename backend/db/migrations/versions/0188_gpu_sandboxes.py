"""GPU sandboxes.

Revision ID: 0188
Revises: 0187
Create Date: 2026-11-08

* ``sandbox_runners.dedicated`` (NOT NULL, default false): the admin's statement that the runner
  host is kept for GPU sandboxes. A GPU sandbox runs only on a dedicated runner.
* ``sandbox_runners.gpus`` (jsonb NOT NULL, default ``[]``): the GPUs the runner's last good
  health check reported (id, vendor, model, memory, and the sandbox holding each).
* ``execution_environments.gpu`` (NOT NULL, default ``none``; CHECK ``none | any | nvidia |
  amd``): the GPU an environment's sandboxes ask for.
* ``environment_sessions.gpu_id`` (nullable): which GPU a session's sandbox got.

The upgrade changes nothing for an existing install: no runner is dedicated, none reports a GPU
and no environment asks for one.

Downgrade refuses while a runner is dedicated or an environment asks for a GPU (the old model
could not express it); otherwise it drops the columns and the constraint. The value set is frozen
here as a literal, never imported.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0188"
down_revision = "0187"
branch_labels = None
depends_on = None

_RUNNERS = "sandbox_runners"
_ENVIRONMENTS = "execution_environments"
_SESSIONS = "environment_sessions"
_GPU_VALUES = "'none', 'any', 'nvidia', 'amd'"


def upgrade() -> None:
    op.add_column(
        _RUNNERS,
        sa.Column("dedicated", sa.Boolean, nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        _RUNNERS,
        sa.Column(
            "gpus",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.create_check_constraint(
        "ck_sandbox_runners_gpus_list", _RUNNERS, "jsonb_typeof(gpus) = 'array'"
    )
    op.add_column(
        _ENVIRONMENTS,
        sa.Column("gpu", sa.Text, nullable=False, server_default=sa.text("'none'")),
    )
    op.create_check_constraint(
        "ck_execution_environments_gpu", _ENVIRONMENTS, f"gpu IN ({_GPU_VALUES})"
    )
    op.add_column(_SESSIONS, sa.Column("gpu_id", sa.Text, nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(
        sa.text(
            "SELECT 1 FROM execution_environments WHERE gpu <> 'none' "
            "UNION ALL SELECT 1 FROM sandbox_runners WHERE dedicated LIMIT 1"
        )
    ).first():
        raise RuntimeError(
            "Cannot downgrade 0188 while an environment asks for a GPU or a runner is "
            "dedicated to GPU sandboxes: set the environments to no GPU and clear the "
            "dedicated flag first."
        )
    op.drop_column(_SESSIONS, "gpu_id")
    op.drop_constraint("ck_execution_environments_gpu", _ENVIRONMENTS, type_="check")
    op.drop_column(_ENVIRONMENTS, "gpu")
    op.drop_constraint("ck_sandbox_runners_gpus_list", _RUNNERS, type_="check")
    op.drop_column(_RUNNERS, "gpus")
    op.drop_column(_RUNNERS, "dedicated")
