"""The size of a sandbox, per runner.

Revision ID: 0187
Revises: 0186
Create Date: 2026-11-05

* ``sandbox_runners``: ``default_cpus`` / ``default_memory_mib`` / ``default_work_mib`` (what a
  record that asks for nothing gets) and ``max_cpus`` / ``max_memory_mib`` / ``max_work_mib`` (the
  most a record on the runner may ask for), all NOT NULL; CHECK: CPUs 1-64, memory 1024-262144
  MiB, ``/work`` 256-65536 MiB, each default at most its maximum. ``host_cpus`` /
  ``host_memory_mib`` (nullable): the Docker host's capacity as the runner's last health check
  reported it - shown, never enforced.
* ``execution_environments.cpus`` / ``memory_mib`` / ``work_mib`` and ``services.cpus``
  (nullable, same bounds; NULL = the runner's default).
* ``environment_sessions.cpus`` / ``memory_mib`` / ``work_mib`` (nullable): the size a session
  started with (NULL: it started before sizes existed, with today's 1 CPU / 2048 MiB / 1024 MiB).

The upgrade keeps every size as it is: each runner's defaults and maximums are today's sizes
(1 CPU, 2048 MiB, 1024 MiB of ``/work``), except that the memory maximum is raised to the largest
``services.memory_mib`` already set (a service may ask for up to 16 GiB).

Downgrade refuses while any environment or service sets a size or any runner is not at today's
sizes (the old model could not express it); otherwise it drops the constraints and columns. The
bounds are frozen here as literals, never imported.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0187"
down_revision = "0186"
branch_labels = None
depends_on = None

_RUNNERS = "sandbox_runners"
_ENVIRONMENTS = "execution_environments"
_SERVICES = "services"
_SESSIONS = "environment_sessions"

_BOUNDS = {
    "cpus": (1, 64),
    "memory_mib": (1024, 262144),
    "work_mib": (256, 65536),
}
_LEGACY = {"cpus": 1, "memory_mib": 2048, "work_mib": 1024}


def _in_bounds(column: str, kind: str) -> str:
    low, high = _BOUNDS[kind]
    return f"{column} BETWEEN {low} AND {high}"


def upgrade() -> None:
    for kind, legacy in _LEGACY.items():
        for prefix in ("default", "max"):
            op.add_column(
                _RUNNERS,
                sa.Column(
                    f"{prefix}_{kind}",
                    sa.Integer,
                    nullable=False,
                    server_default=sa.text(str(legacy)),
                ),
            )
            op.create_check_constraint(
                f"ck_sandbox_runners_{prefix}_{kind}",
                _RUNNERS,
                _in_bounds(f"{prefix}_{kind}", kind),
            )
        op.create_check_constraint(
            f"ck_sandbox_runners_default_within_max_{kind}",
            _RUNNERS,
            f"default_{kind} <= max_{kind}",
        )
    op.add_column(_RUNNERS, sa.Column("host_cpus", sa.Integer, nullable=True))
    op.add_column(_RUNNERS, sa.Column("host_memory_mib", sa.Integer, nullable=True))
    op.create_check_constraint(
        "ck_sandbox_runners_host",
        _RUNNERS,
        "(host_cpus IS NULL OR host_cpus > 0) AND (host_memory_mib IS NULL OR host_memory_mib > 0)",
    )
    # The memory maximum keeps every service memory already set within it.
    op.execute(
        sa.text(
            "UPDATE sandbox_runners SET max_memory_mib = GREATEST(max_memory_mib, "
            "COALESCE((SELECT max(memory_mib) FROM services), 0))"
        )
    )
    for table, kinds in (
        (_ENVIRONMENTS, ("cpus", "memory_mib", "work_mib")),
        (_SERVICES, ("cpus",)),
        (_SESSIONS, ("cpus", "memory_mib", "work_mib")),
    ):
        for kind in kinds:
            op.add_column(table, sa.Column(kind, sa.Integer, nullable=True))
            op.create_check_constraint(
                f"ck_{table}_{kind}_bounds", table, f"{kind} IS NULL OR " + _in_bounds(kind, kind)
            )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(
        sa.text(
            "SELECT 1 FROM execution_environments WHERE cpus IS NOT NULL OR memory_mib IS NOT "
            "NULL OR work_mib IS NOT NULL UNION ALL SELECT 1 FROM services WHERE cpus IS NOT NULL "
            "LIMIT 1"
        )
    ).first():
        raise RuntimeError(
            "Cannot downgrade 0187 while an environment or a service sets its own CPUs, memory "
            "or work space: clear them first."
        )
    if bind.execute(
        sa.text(
            "SELECT 1 FROM sandbox_runners WHERE default_cpus <> 1 OR max_cpus <> 1 OR "
            "default_memory_mib <> 2048 OR default_work_mib <> 1024 OR max_work_mib <> 1024 LIMIT 1"
        )
    ).first():
        raise RuntimeError(
            "Cannot downgrade 0187 while a sandbox runner is not at today's sizes (1 CPU, 2 GiB, "
            "1 GiB of work space): set them back first."
        )
    for table, kinds in (
        (_SESSIONS, ("cpus", "memory_mib", "work_mib")),
        (_SERVICES, ("cpus",)),
        (_ENVIRONMENTS, ("cpus", "memory_mib", "work_mib")),
    ):
        for kind in kinds:
            op.drop_constraint(f"ck_{table}_{kind}_bounds", table, type_="check")
            op.drop_column(table, kind)
    op.drop_constraint("ck_sandbox_runners_host", _RUNNERS, type_="check")
    op.drop_column(_RUNNERS, "host_memory_mib")
    op.drop_column(_RUNNERS, "host_cpus")
    for kind in _LEGACY:
        op.drop_constraint(f"ck_sandbox_runners_default_within_max_{kind}", _RUNNERS, type_="check")
        for prefix in ("max", "default"):
            op.drop_constraint(f"ck_sandbox_runners_{prefix}_{kind}", _RUNNERS, type_="check")
            op.drop_column(_RUNNERS, f"{prefix}_{kind}")
