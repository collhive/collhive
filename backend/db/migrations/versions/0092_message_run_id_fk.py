"""messages.automation_run_id becomes a real FK to automation_runs.id.

Revision ID: 0092
Revises: 0091
Create Date: 2026-09-04

Before migration 0090, ``automation_run_id`` was a bare, un-FK'd UUID token minted
by the automation runner to group a run's messages under one divider — there was no
``automation_runs`` table for it to reference.  Migration 0090
added that table but wrote no rows to it (its own
docstring: "adds no writer" — there is no historical run data to
reconstruct, only per-CALL ``audit_tool_calls`` rows, which carry no
run-start/finish boundary).  the runner is the first writer: as of this
release, every NEW run mints its ``automation_runs.id`` and reuses that
SAME value as the message-tagging token — see
``backend/automations/graph_runner.py::run_graph``'s module docstring for
why the two are now the same value by construction, not merely a
convention.

This migration makes that relationship real:

1. **Backfill (one-way, documented — same posture as every other automations
   backfill on this table's neighbours):** any EXISTING
   ``messages.automation_run_id`` token has no matching ``automation_runs``
   row (migration 0090 wrote none, and every run before this release predates the
   table) — every such token is set to ``NULL``.  Legacy run history is
   therefore no longer groupable by run divider on reload; the messages
   themselves are untouched, only the grouping token is cleared.  This is
   the ONLY correct choice — leaving the orphaned tokens in place would
   make the FK constraint below impossible to add (Postgres validates a
   non-``NOT VALID`` FK against every existing row), and inventing
   ``automation_runs`` rows to match them would fabricate history
   (start/finish times, status, trigger) nothing recorded.
2. **FK**: ``fk_messages_automation_run_id`` — ``messages.automation_run_id``
   REFERENCES ``automation_runs.id`` ``ON DELETE SET NULL`` (mirrors the
   column's pre-existing SET NULL *intent*, now DB-enforced: a run being
   deleted — cascading from its instance/blueprint — must not delete chat
   history, only the run-divider grouping on the surviving messages).

Reversible in SHAPE (the FK constraint drops cleanly) but NOT in DATA: the
NULLed tokens from step 1 are not recoverable on downgrade — same
"schema round-trips, data may not" posture the automations work has followed
throughout (see migrations 0083/0084's own docstrings).

Renumbered to 0092 (revising 0091, migration
``0091_persona_consulted_trace_event.py``) rather than colliding with it — same
"the later-authored slice renumbers around the earlier one" resolution
0091's own docstring records for the collision it hit. This migration's
``down_revision`` points at 0091.
"""

from alembic import op
from sqlalchemy import text

revision = "0092"
down_revision = "0091"
branch_labels = None
depends_on = None

_FK_NAME = "fk_messages_automation_run_id"


def upgrade() -> None:
    # 1. Backfill: NULL any orphan token with no matching automation_runs row.
    op.execute(
        text(
            "UPDATE messages SET automation_run_id = NULL "
            "WHERE automation_run_id IS NOT NULL "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM automation_runs WHERE automation_runs.id = messages.automation_run_id"
            ")"
        )
    )

    # 2. Add the FK, ON DELETE SET NULL.
    op.create_foreign_key(
        _FK_NAME,
        "messages",
        "automation_runs",
        ["automation_run_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    # Drops cleanly — the column itself, and its data (whatever value it
    # holds post-upgrade, incl. any run rows written after this migration
    # ran), are untouched. Only the FK constraint is removed. The tokens
    # NULLed by step 1's backfill are NOT restored — see the module
    # docstring's "Reversible in SHAPE but NOT in DATA" note.
    op.drop_constraint(_FK_NAME, "messages", type_="foreignkey")
