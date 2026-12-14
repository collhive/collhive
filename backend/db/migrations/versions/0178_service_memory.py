"""A service's container memory.

Revision ID: 0178
Revises: 0177
Create Date: 2026-11-02

``services.memory_mib`` (INTEGER NOT NULL, default 2048, CHECK 1024..16384): the memory limit of
the service's warm container. Each concurrent call gets an equal share of it (net of the
container's tmpfs) and a share below the 320 MiB floor is refused on save, so the setting caps
how many calls a service may run at once.

Existing services lose no capacity: each is backfilled to the smallest memory that gives its
current ``max_concurrent_calls`` the floor (calls * 320 MiB plus 160 MiB of tmpfs), rounded up to
the next 64 MiB, never below 2048, capped at 16384. A service whose count cannot fit even at 16384
keeps the runner's clamp and the page's warning. Each raised service is logged (id, name, old and
new memory). The concurrency column's server default moves from 8 to 5 (the most 2048 MiB carries).

Downgrade drops the column and its CHECK and restores the old default. The floor, tmpfs and the
bounds are frozen here as literals, never imported.
"""

from __future__ import annotations

import logging

import sqlalchemy as sa
from alembic import op

revision = "0178"
down_revision = "0177"
branch_labels = None
depends_on = None

_LOG = logging.getLogger("alembic.runtime.migration")
_CHECK = "ck_services_memory_mib"
_FLOOR_MIB = 320
_TMPFS_MIB = 160  # /tmp 128 + /dev/shm 32
_DEFAULT_MIB = 2048
_MIN_MIB, _MAX_MIB = 1024, 16384
_STEP_MIB = 64


def _backfilled(calls: int) -> int:
    needed = calls * _FLOOR_MIB + _TMPFS_MIB
    rounded = -(-needed // _STEP_MIB) * _STEP_MIB
    return min(_MAX_MIB, max(_DEFAULT_MIB, rounded))


def upgrade() -> None:
    op.add_column(
        "services",
        sa.Column(
            "memory_mib", sa.Integer, nullable=False, server_default=sa.text(str(_DEFAULT_MIB))
        ),
    )
    op.create_check_constraint(_CHECK, "services", f"memory_mib BETWEEN {_MIN_MIB} AND {_MAX_MIB}")
    op.alter_column("services", "max_concurrent_calls", server_default=sa.text("5"))
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT s.id, m.display_name, s.max_concurrent_calls FROM services s "
            "JOIN mcp_servers m ON m.id = s.id ORDER BY m.display_name"
        )
    ).all()
    for service_id, name, calls in rows:
        memory = _backfilled(calls)
        if memory == _DEFAULT_MIB:
            continue
        bind.execute(
            sa.text("UPDATE services SET memory_mib = :m WHERE id = :i"),
            {"m": memory, "i": service_id},
        )
        _LOG.info(
            "service %s (%s): memory_mib %d -> %d for %d concurrent calls%s",
            service_id,
            name,
            _DEFAULT_MIB,
            memory,
            calls,
            " (capped: the runtime clamp applies)"
            if memory == _MAX_MIB and calls * _FLOOR_MIB + _TMPFS_MIB > _MAX_MIB
            else "",
        )


def downgrade() -> None:
    op.alter_column("services", "max_concurrent_calls", server_default=sa.text("8"))
    op.drop_constraint(_CHECK, "services", type_="check")
    op.drop_column("services", "memory_mib")
