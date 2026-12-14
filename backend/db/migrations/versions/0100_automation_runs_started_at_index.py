"""automation_runs: covering index on started_at.

Revision ID: 0100
Revises: 0099
Create Date: 2026-09-15

Renumbered 0099 -> 0100 (this file's own commit history): another branch
(`0099_persona_name_unique.py`) claimed revision "0099"
first and merges first — two migrations can't share one revision id,
so this one moves to the next slot instead.

`backend/services/automation_runs_admin.py::get_automation_runs_summary`
(the admin-wide Overview "Runs today"/"Failed runs" source) filters `automation_runs` by `started_at >= :cutoff` with no
`instance_id` predicate at all — the only existing index,
`ix_automation_runs_instance_started (instance_id, started_at DESC)`
(migration ``0090_blueprint_instances``), is useless here since its
leading column isn't in the query's WHERE clause. Confirmed by hand
before this migration (`EXPLAIN`): a plain `Seq Scan on automation_runs`
filtered by `started_at`. Not urgent at today's row counts, but this is
the one admin-wide read here that grows with every run ever executed —
adding the index now is cheap and avoids a scan that gets slower every
day this table exists.

Reversible: downgrade drops the index.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0100"
down_revision = "0099"
branch_labels = None
depends_on = None

_TABLE = "automation_runs"
_INDEX = "ix_automation_runs_started_at"


def upgrade() -> None:
    op.create_index(_INDEX, _TABLE, [sa.text("started_at DESC")])


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
