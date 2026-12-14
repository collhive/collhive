"""automation_paths.when — pin the true/false branch mapping.

Revision ID: 0080
Revises: 0079
Create Date: 2026-08-16

Closes the "positional convention" placeholder ``_select_outcome_key`` used
(``automation_paths`` ordered by ``created_at``/``id``, first row = the TRUE
branch, second = FALSE) — a placeholder that is
a real bug in waiting:
deleting and recreating an outcome (the path-lifecycle UI, no reordering
needed) silently inverts a condition, because the "order" it inherits is an
accident of ``created_at``, not an authored fact.

New column
----------
``automation_paths.when`` — TEXT NOT NULL, CHECK ``"when" IN ('true',
'false')`` (see ``backend.db.constants.PathWhen``), ``UNIQUE
(condition_step_id, when)`` — a condition step has AT MOST one ``true`` path
and one ``false`` path. Quoted throughout (``"when"``) because ``WHEN`` is a
reserved SQL keyword.

Backfill
--------
Nothing composes a condition step yet (the composer will be the first to), so
every existing ``automation_paths`` row is seeded/test data. Backfilled by
the SAME ordering the retired positional convention used
(``created_at``/``id`` per ``condition_step_id``): the first path becomes
``when='true'``, the second (if any) becomes ``when='false'``.

**Fails loudly, before any DDL, if any ``condition_step_id`` has more than 2
existing path rows** — that state is meaningless under the two-branch
(true/false) model this migration (and the ``UNIQUE(condition_step_id,
when)`` constraint it adds) assumes, and silently assigning the extras
``when='false'`` would violate that same UNIQUE constraint moments later.
Nothing in the schema or any shipped code path can produce >2 paths on one
condition today (the locked design is a single generic predicate with
exactly two possible outcomes) — a fail-loud RuntimeError here means the
assumption has been violated somewhere unexpected, which deserves
investigation, not a silent extras-get-clobbered "fix".

Engine change (companion, same commit)
---------------------------------------
``backend/automations/graph_runner.py::_select_outcome_key`` now selects the
path whose ``when`` matches the condition's boolean result, instead of
authoring order — the positional fallback and its "must pin this"
comments are deleted from that module (see the module's own diff). Semantics
for a condition with fewer than two paths are UNCHANGED: true with no
``when='true'`` row still raises ``ConditionEvaluationError`` (genuinely
unroutable); false with no ``when='false'`` row still prunes (returns
``None``) — the legitimate "notify me only when X" shape.

Reversible: downgrade drops the UNIQUE constraint, the CHECK, and the
column. Clean regardless of data (dropping the column removes any values,
same precedent as prior narrowing/additive-column downgrades in this
domain — e.g. migrations 0076/0078).
"""

import logging

import sqlalchemy as sa
from alembic import op

revision = "0080"
down_revision = "0079"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_PATHS = "automation_paths"
_WHEN_CHECK = "ck_automation_paths_when"
_WHEN_UNIQUE = "uq_automation_paths_condition_step_when"


def _fail_if_more_than_two_paths(conn: sa.engine.Connection) -> None:
    """Raise loudly if any condition_step_id has >2 automation_paths rows —
    see the module docstring's "Backfill" section for why this must fail
    rather than silently assign a conflicting 'false' to the extras."""
    offenders = conn.execute(
        sa.text(
            f"""
            SELECT condition_step_id, count(*) AS n
            FROM {_PATHS}
            GROUP BY condition_step_id
            HAVING count(*) > 2
            """
        )
    ).fetchall()
    if offenders:
        detail = ", ".join(f"{row.condition_step_id} ({row.n} paths)" for row in offenders)
        raise RuntimeError(
            "automation_paths.when backfill: found condition_step_id(s) with "
            f"more than 2 outcome paths — meaningless under the two-branch "
            f"(true/false) model this migration assumes: {detail}. Nothing "
            "in the shipped product can produce this today; investigate "
            "before re-running this migration rather than patching around it."
        )


def upgrade() -> None:
    conn = op.get_bind()

    # Fail loudly BEFORE any DDL if the two-branch assumption doesn't hold.
    _fail_if_more_than_two_paths(conn)

    op.add_column(_PATHS, sa.Column("when", sa.Text(), nullable=True))

    # Backfill by authoring order (created_at, id) — the same ordering the
    # engine's positional fallback used, retired by this migration's
    # companion graph_runner.py change.
    result = conn.execute(
        sa.text(
            f"""
            WITH ranked AS (
                SELECT id, ROW_NUMBER() OVER (
                    PARTITION BY condition_step_id ORDER BY created_at, id
                ) AS rn
                FROM {_PATHS}
            )
            UPDATE {_PATHS} p
            SET "when" = CASE WHEN r.rn = 1 THEN 'true' ELSE 'false' END
            FROM ranked r
            WHERE p.id = r.id
            RETURNING p.id
            """
        )
    )
    backfilled = result.rowcount
    if backfilled:
        logger.warning(
            "automation_paths.when backfill: assigned 'when' to %s existing "
            "path row(s) by authoring order (created_at/id).",
            backfilled,
        )

    op.alter_column(_PATHS, "when", nullable=False)
    op.create_check_constraint(_WHEN_CHECK, _PATHS, "\"when\" IN ('true', 'false')")
    op.create_unique_constraint(_WHEN_UNIQUE, _PATHS, ["condition_step_id", "when"])


def downgrade() -> None:
    op.drop_constraint(_WHEN_UNIQUE, _PATHS, type_="unique")
    op.drop_constraint(_WHEN_CHECK, _PATHS, type_="check")
    op.drop_column(_PATHS, "when")
