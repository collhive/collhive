"""Backfill automation_edges for existing automations.

Revision ID: 0079
Revises: 0078
Create Date: 2026-08-15

Part 1 of a 2-way slicing: **this migration makes the graph TRUE for every automation, old and
new** — behaviour-neutral, purely additive. ``run_graph``
(``backend/automations/graph_runner.py``) stays UNWIRED —
the linear ``run_automation`` loop is still the only code path that executes
a live automation, and it ignores ``automation_edges`` entirely. Wiring the
engine is a later, separate change.

The trap this migration exists to close
----------------------------------------
``backend/api/automations.py::create_automation`` has never written
``automation_edges`` rows (verified: zero references before this commit's
companion application-code change, landed alongside this migration). A
migration that only backfills the PAST would therefore leave every
automation created going forward with no edges — once the engine wires
``run_graph``, such an automation would find nothing reachable from its
trigger and dispatch zero steps. This migration handles the past; the
companion change to ``create_automation`` (same commit) handles the future.

What this migration does
-------------------------
For every automation that has ``automation_steps`` rows but ZERO
``automation_edges`` rows, create a single-path chain of plain
(``outcome_key IS NULL`` — no branching exists yet) edges that EXACTLY
mirrors the order the OLD linear runner executes (``backend/automations/
runner.py``), not a naive role-then-position ordering (an earlier version of
this migration sorted by ``(role_rank, position, id)``, which diverges from
the runner whenever action/delivery positions interleave — see the
"Ordering correction" note below):

1. The chain's ROOT is the lowest-``position`` TRIGGER step. Any OTHER
   trigger step on the same automation is left OUT of the chain entirely —
   unchained, with zero edges of its own — because a trigger is a graph
   ROOT, never an interior node (a second trigger is a second, independent
   entry point into the same automation, by design). The
   previous version of this migration chained a second trigger as an
   interior node (``T0 -> T1 -> A -> D``), which is wrong.
2. From that root, the chain continues through every ACTION/DELIVERY step
   ordered by ``position`` ALONE — mirroring
   ``runner.py``'s ``work_steps = sorted((s for s in steps if s.role in
   (ACTION, DELIVERY)), key=lambda s: s.position)`` exactly, including role
   ties (an action and a delivery step can legitimately share adjacent
   positions and interleave, e.g. positions 0,1,2,3 = action, delivery,
   action, delivery — the runner walks them in that literal position order,
   not grouped by role).
3. CONDITION steps are NOT chained at all — zero edges in, zero edges out —
   because the linear runner ignores them entirely today (see
   ``runner.py``'s commented-out ``# condition_steps = ...`` line; its
   ``work_steps`` filter is ACTION/DELIVERY only). No automation has a
   condition step yet (nothing composes one), so this is currently a no-op
   in practice, but it is the behaviour-mirroring choice if one ever exists
   before the DAG executor is wired. ``for_each``/other roles are likewise
   never chained, for the same reason.
4. Within the trigger tier and the work tier, ``id`` is the final
   deterministic tie-break (the runner's tie-break for same-position work
   steps is incidental Python sort-stability over whatever order the prior
   ``(role, position)`` DB query returned them in — not a documented
   contract — so ``id`` here is a reasonable, deterministic stand-in, not a
   byte-for-byte replication of that incidental behaviour).

Implemented as a single window-function INSERT (``LEAD() OVER (PARTITION BY
automation_id ORDER BY chain_tier, chain_position, id)`` over a
``root_trigger UNION ALL work-steps`` CTE) rather than row-by-row Python, so
it scales to every automation in one statement.

Ordering correction (made before this migration ever shipped to
production)
------------------------------------------------------------------------
The original draft of this migration sorted ALL steps by
``(role_rank, position, id)`` — trigger, then every condition, then every
action, then every delivery, each role-group internally ordered by
position. That backfills a DIFFERENT graph than the runner executes
whenever action/delivery positions interleave: e.g. steps at positions
``A0, D1, A2, D3`` (alternating action/delivery) would backfill as
``T -> A0 -> A2 -> D1 -> D3`` (role-grouped) but the runner actually
executes ``A0 -> D1 -> A2 -> D3`` (position-only). Because this backfilled
edge chain becomes the PERMANENT execution order once the engine wires
``run_graph``, this divergence had to be fixed before any deployment ran
this migration, not patched later. Condition-step chaining was corrected
for the same reason — the runner has never executed conditions, so
chaining one as an interior node would misrepresent execution order
(harmless today only because zero automations have a condition step).

- **Idempotent** — an automation that already has >=1 edge row is excluded
  from the eligible set entirely (``NOT IN (SELECT DISTINCT automation_id
  FROM automation_edges)``), so a re-run backfills nothing further.
- **Degenerate shapes tolerated, not crashed on** — an automation with
  nothing to chain (e.g. trigger-only, or two triggers and nothing else)
  gets zero edges, correctly, not an error: the window function's
  ``LEAD()`` is NULL for a chain of one (or zero) member(s). An automation
  missing a role (e.g. no delivery step) simply chains whatever
  action/delivery steps it does have, in position order.
- **Logged, not silent** — ``upgrade()`` logs (WARNING, mirroring migrations
  0076/0078's style) counts of automations backfilled / already-had-edges
  (skipped) / degenerate (eligible but zero edges created).

Reversibility (the sentinel trick)
------------------------------------
Every edge this migration inserts is stamped with a fixed SENTINEL
``created_at`` timestamp (``_BACKFILL_SENTINEL_CREATED_AT``, year 2000 —
never a real automation's creation time) instead of ``now()``. This is what
makes ``downgrade()`` precise: it deletes exactly the rows carrying that
sentinel, and ONLY those — never touching edges the companion
``create_automation`` change writes with a genuine ``now()`` timestamp for
automations created after this migration deploys. Without the sentinel,
migration-backfilled edges and API-created edges would be structurally
indistinguishable (both are plain single-path chains — the composer can't
author branches yet), so a downgrade could not tell them apart by content
alone. Verified up -> down -> up clean.
"""

import logging
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "0079"
down_revision = "0078"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_STEPS = "automation_steps"
_EDGES = "automation_edges"

# Fixed sentinel timestamp stamped on every edge THIS migration creates, so
# downgrade() can delete exactly those rows (and no others) — see the module
# docstring's "Reversibility" section. Never a real created_at value. A real
# datetime (not a string) — the async asyncpg driver binds TIMESTAMPTZ
# parameters as datetime objects, not ISO strings.
_BACKFILL_SENTINEL_CREATED_AT = datetime(2000, 1, 1, tzinfo=UTC)

# Chain membership + ordering — mirrors backend/automations/runner.py
# EXACTLY (see the module docstring's "What this migration does" /
# "Ordering correction" sections):
#   chain_tier 0 — the single lowest-position TRIGGER step per automation
#                  (the chain's root; any other trigger is left unchained).
#   chain_tier 1 — every ACTION/DELIVERY step, ordered by chain_position
#                  (= its own ``position`` column) ALONE, role-blind — this
#                  is runner.py's ``work_steps = sorted(steps_of_role(ACTION,
#                  DELIVERY), key=lambda s: s.position)``.
# CONDITION/FOR_EACH/other-role steps are excluded from both tiers entirely
# (never selected into this CTE) — the runner never executes them, so they
# get zero edges, matching that behaviour.
_CHAIN_MEMBERS_CTE = f"""
    eligible AS (
        SELECT id, automation_id, role, position
        FROM {_STEPS}
        WHERE automation_id NOT IN (SELECT DISTINCT automation_id FROM {_EDGES})
    ),
    root_trigger AS (
        SELECT DISTINCT ON (automation_id) id, automation_id
        FROM eligible
        WHERE role = 'trigger'
        ORDER BY automation_id, position, id
    ),
    chain_members AS (
        SELECT id, automation_id, 0 AS chain_tier, 0 AS chain_position
        FROM root_trigger
        UNION ALL
        SELECT id, automation_id, 1 AS chain_tier, position AS chain_position
        FROM eligible
        WHERE role IN ('action', 'delivery')
    )
"""


def _backfill_edges(conn: sa.engine.Connection) -> tuple[int, int, int]:
    """Create the linear edge chain for every automation lacking edges.

    Returns ``(backfilled, skipped, degenerate)``:
      backfilled — automations that got >=1 edge created.
      skipped    — automations that already had >=1 edge (untouched).
      degenerate — eligible automations (no pre-existing edges) that got
                   ZERO edges created (nothing to chain — e.g. trigger-only,
                   or two triggers and nothing else).

    Exposed as a standalone function (not inlined in ``upgrade()``) so tests
    can invoke it directly, twice in a row, against the same connection to
    verify idempotency without going through alembic's revision bookkeeping
    (which would no-op a second ``command.upgrade`` to the same revision
    without ever re-running this body).
    """
    total_with_steps = conn.execute(
        sa.text(f"SELECT COUNT(DISTINCT automation_id) FROM {_STEPS}")
    ).scalar_one()
    already_has_edges = conn.execute(
        sa.text(f"SELECT COUNT(DISTINCT automation_id) FROM {_EDGES}")
    ).scalar_one()

    result = conn.execute(
        sa.text(
            f"""
            WITH
            {_CHAIN_MEMBERS_CTE},
            ordered AS (
                SELECT
                    id,
                    automation_id,
                    LEAD(id) OVER (
                        PARTITION BY automation_id
                        ORDER BY chain_tier, chain_position, id
                    ) AS next_id
                FROM chain_members
            )
            INSERT INTO {_EDGES}
                (id, automation_id, from_step_id, to_step_id, outcome_key, created_at)
            SELECT gen_random_uuid(), automation_id, id, next_id, NULL, :sentinel
            FROM ordered
            WHERE next_id IS NOT NULL
            RETURNING automation_id
            """
        ),
        {"sentinel": _BACKFILL_SENTINEL_CREATED_AT},
    )
    backfilled_automation_ids = {row.automation_id for row in result}

    eligible_count = total_with_steps - already_has_edges
    degenerate_count = eligible_count - len(backfilled_automation_ids)

    return len(backfilled_automation_ids), already_has_edges, degenerate_count


def upgrade() -> None:
    conn = op.get_bind()
    backfilled, skipped, degenerate = _backfill_edges(conn)
    logger.warning(
        "automation_edges backfill: %s automation(s) backfilled with an edge "
        "chain, %s already had edges (skipped, idempotent no-op), %s "
        "degenerate (eligible but produced zero edges — single-step or "
        "stepless automation)",
        backfilled,
        skipped,
        degenerate,
    )


def downgrade() -> None:
    conn = op.get_bind()
    result = conn.execute(
        sa.text(f"DELETE FROM {_EDGES} WHERE created_at = :sentinel"),
        {"sentinel": _BACKFILL_SENTINEL_CREATED_AT},
    )
    logger.warning(
        "automation_edges backfill downgrade: removed %s sentinel-stamped edge(s)",
        result.rowcount,
    )
