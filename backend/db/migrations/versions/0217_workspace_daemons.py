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

``ck_audit_admin_actions_action_type`` gains ``environment_session_daemons_restarted`` (an admin
restarting a running sandbox's daemons): the allowed set is read from the constraint itself (as
0210 did) and the downgrade removes the value and leaves the constraint NOT VALID (the audit table
is append-only).

CHECK ``ck_<table>_daemons``: NULL, or a list of 1 to 4 objects. The fields of each daemon, the
distinct names and the limits against the sandbox's own memory and processes need more than a
CHECK can say: the service layer enforces them.

The upgrade changes nothing for an existing install: every workspace has none, so no image hash
changes. Downgrade refuses while a workspace declares daemons, which an admin can remove; the
frozen copies on builds are dropped with the column (they hold what was, not what is).
"""

from __future__ import annotations

import re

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


_ADMIN_TABLE = "audit_admin_actions"
_ADMIN_CK = "ck_audit_admin_actions_action_type"
_NEW_ACTIONS = ("environment_session_daemons_restarted",)


def _allowed_actions() -> list[str]:
    row = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
                "JOIN pg_class t ON t.oid = c.conrelid "
                "WHERE c.conname = :n AND t.relname = :t"
            ),
            {"n": _ADMIN_CK, "t": _ADMIN_TABLE},
        )
        .scalar_one()
    )
    return re.findall(r"'([a-z0-9_]+)'", row)


def _set_actions(values: list[str], *, not_valid: bool = False) -> None:
    csv = ", ".join(f"'{v}'" for v in values)
    op.execute(f'ALTER TABLE "{_ADMIN_TABLE}" DROP CONSTRAINT "{_ADMIN_CK}"')
    op.execute(
        f'ALTER TABLE "{_ADMIN_TABLE}" ADD CONSTRAINT "{_ADMIN_CK}" '
        f"CHECK (action_type IN ({csv})){' NOT VALID' if not_valid else ''}"
    )


def upgrade() -> None:
    for table, constraint in _TABLES:
        op.add_column(table, sa.Column("daemons", postgresql.JSONB(astext_type=sa.Text())))
        op.create_check_constraint(constraint, table, _CHECK)
    current = _allowed_actions()
    _set_actions(current + [v for v in _NEW_ACTIONS if v not in current])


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
    _set_actions([v for v in _allowed_actions() if v not in _NEW_ACTIONS], not_valid=True)
