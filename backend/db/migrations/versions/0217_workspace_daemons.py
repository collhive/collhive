"""Daemons of a workspace.

Revision ID: 0217
Revises: 0216
Create Date: 2026-12-28

A workspace (execution environment) may declare up to four daemons: long-running processes
CollHive starts with an environment session's sandbox and keeps up between tool calls. The fields
are a service's daemons (``backend/schemas/service_daemons.py``), stored the same way: the JSON of
each daemon in one nullable ``daemons`` jsonb column (NULL: none).

* ``execution_environments.daemons``: the workspace's daemons. They are part of the image hash
  when there are some, so a change is a new image and a session starts with the daemons of the
  image it starts on.
* ``environment_builds.daemons``: the copy a build was queued with, so a later edit cannot change
  what a queued build (or a test run on it) starts.

CHECK ``ck_<table>_daemons``: NULL, or a list of 1 to 4 objects. The fields of each daemon, the
distinct names and the limits against the sandbox's own memory and processes need more than a
CHECK can say: the service layer enforces them.

The upgrade changes nothing for an existing install: every workspace has none, so no image hash
changes. Downgrade refuses while a workspace declares daemons, which an admin can remove; the
frozen copies on builds are dropped with the column (they hold what was, not what is).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0217"
down_revision = "0216"
branch_labels = None
depends_on = None

_CHECK = (
    "daemons IS NULL OR (jsonb_typeof(daemons) = 'array' AND jsonb_array_length(daemons) "
    "BETWEEN 1 AND 4)"
)
_TABLES = (
    ("execution_environments", "ck_execution_environments_daemons"),
    ("environment_builds", "ck_environment_builds_daemons"),
)


def upgrade() -> None:
    for table, constraint in _TABLES:
        op.add_column(table, sa.Column("daemons", postgresql.JSONB(astext_type=sa.Text())))
        op.create_check_constraint(constraint, table, _CHECK)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(
        sa.text("SELECT 1 FROM execution_environments WHERE daemons IS NOT NULL LIMIT 1")
    ).first():
        raise RuntimeError(
            "Cannot downgrade 0217 while a workspace declares daemons: remove the daemons from "
            "those workspaces first."
        )
    for table, constraint in reversed(_TABLES):
        op.drop_constraint(constraint, table, type_="check")
        op.drop_column(table, "daemons")
