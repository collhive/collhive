"""Automation graph-model schema.

Revision ID: 0076
Revises: 0075
Create Date: 2026-08-13

Turns the automation composer's data model from an implicit linear chain
(``automation_steps.role`` + ``position``) into an explicit DAG, WITHOUT
touching how any running automation executes. This migration is PURELY
ADDITIVE (expand side of an expand/contract split) — the OLD role+position
runner (``backend/automations/runner.py``) and scheduler
(``backend/automations/scheduler.py``), which still read
``automations.next_run_at`` and (``role``, ``position``) ordering, are
UNCHANGED and keep working exactly as before. Nothing executes the new
graph yet; that is a later step (which also DROPS
``automations.next_run_at`` once the scheduler is rewritten to claim
trigger STEPS directly — see the "DECISIONS LOCKED + final schema"
design notes for the full design + the additive/contract split
rationale).

Changes
-------
1. Widen the ``automation_blocks``/``automation_steps`` kind/role/
   (kind,subtype) CHECKs to admit two new graph-model primitives:
     - ``for_each`` kind/role/subtype — the loop primitive block (config
       carries a default item cap + hard safety ceiling; the user binds the
       list to iterate + per-run cap in the step's ``params``).
     - ``condition`` kind gains its first subtype, ``expression`` — a SINGLE
       generic predicate (``{left_ref, operator, right, outcomes[]}``); the
       operator vocabulary is an app-layer allowlist, not a DB CHECK (one
       unified generic expression rather than discrete predicate
       subtypes — a new condition *block* is admin authoring, not a
       migration).
   Every node stays a block instance — ``automation_steps.block_id`` stays
   NOT NULL (uniform node model; no null-block_id structural nodes).

2. NEW ``automation_paths`` — a condition step's named outcomes ("branches";
   a real row per outcome, not embedded in ``params`` —
   gives edge->outcome referential integrity + a stable per-surface
   identity). ``UNIQUE(condition_step_id, outcome_key)``.

3. NEW ``automation_edges`` — the DAG. One table expresses fan-out (N edges
   from a step), fan-in (N edges into a step), and branching (edges leaving
   a condition, carrying the ``outcome_key`` of the path they belong to).
     - ``UNIQUE(from_step_id, to_step_id, outcome_key) NULLS NOT DISTINCT``
       — no duplicate edges, including two *plain* edges (both ``outcome_key``
       NULL) between the same pair of steps (``NULLS NOT DISTINCT``, PG15+,
       treats NULL outcome_keys as equal so the default "NULL is distinct"
       loophole can't admit a duplicate plain edge).
     - ``CHECK(from_step_id <> to_step_id)`` — no self-loop.
     - Composite FK ``(from_step_id, outcome_key) ->
       automation_paths(condition_step_id, outcome_key)`` — branch
       integrity: an edge leaving a condition along a named branch must
       reference a REAL outcome of that condition. NULL semantics (Postgres
       FK default MATCH SIMPLE): if ANY column in a composite FK is NULL,
       the constraint is not checked for that row — so a plain edge
       (``outcome_key IS NULL``, i.e. not leaving a condition along a named
       branch) is NEVER constrained by this FK. Only branch edges are
       checked. Verified by
       ``backend/tests/integration/test_automation_graph_schema.py``.

4. ``automation_steps`` additive columns:
     - ``container_step_id`` — nullable self-FK, ON DELETE CASCADE (locked
       decision: deleting a for_each step deletes its body — body steps
       reference ``{each.*}`` and are meaningless outside the loop).
     - ``output_key`` — nullable variable-namespace handle,
       ``UNIQUE(automation_id, output_key)`` (a plain UNIQUE already permits
       multiple NULLs in Postgres — confirmed, no partial index needed).
     - ``next_run_at`` — nullable, indexed; the future per-trigger scheduler
       cursor (``automations.next_run_at`` is dropped
       only once the scheduler claims trigger steps directly — kept
       here, unchanged, as the live cursor).
   ``position`` is unchanged (kept — repurposed to display-order-within-
   column; execution order for the graph model comes from
   ``automation_edges``, decided but not consumed until the runner reads them).

5. Webhook sidecars (``automation_trigger_webhooks`` /
   ``automation_delivery_webhooks``) — locked decision, re-key to the
   owning STEP: add ``step_id UUID FK -> automation_steps.id ON DELETE
   CASCADE, UNIQUE``; backfill from each automation's single existing
   trigger/delivery step (deterministic: earliest ``position`` if more than
   one somehow exists); drop the old ``UNIQUE(automation_id)`` (the column
   itself is KEPT, non-unique, for scope/cascade). A webhook row with no
   matching step is left with ``step_id IS NULL`` and logged via a
   migration-time WARNING (not failed).

6. Backfill: for every automation with a trigger step, copy
   ``automations.next_run_at`` onto that trigger step's new
   ``next_run_at``. ``automations.next_run_at`` is left in place and
   populated — the old scheduler still reads it exclusively.

Deliberately NOT done here: backfilling
``automation_edges`` for existing linear automations. The task's explicit
scope is schema-only; the old runner/scheduler never read edges, so an
existing automation renders/runs identically whether or not it has edge
rows yet — that backfill is optional and can land here or with the runner change
(explicitly called out as either-is-fine in the locked decision).

Reversible: downgrade drops the new tables/columns, restores the webhook
``UNIQUE(automation_id)`` constraints, and narrows the CHECKs back to their
pre-0076 text. Clean only if no ``for_each``/``condition-expression`` block
rows and no ``automation_paths``/``automation_edges`` rows exist at
downgrade time (same documented precedent as prior narrowing downgrades,
e.g. migrations 0067/0068/0072) — dropping the tables removes any such rows
regardless, so the CHECK narrowing itself only fails if a ``for_each`` or
``condition/expression`` *block* row survives, which the down() migration
does not attempt to clean up (mirrors precedent: these narrowing downgrades
assume a clean-slate rollback, not production data surgery).
"""

import logging

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0076"
down_revision = "0075"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_BLOCKS = "automation_blocks"
_STEPS = "automation_steps"
_AUTOMATIONS = "automations"
_PATHS = "automation_paths"
_EDGES = "automation_edges"
_TRIGGER_WEBHOOKS = "automation_trigger_webhooks"
_DELIVERY_WEBHOOKS = "automation_delivery_webhooks"

_KIND_CHECK = "ck_automation_blocks_kind"
_ROLE_CHECK = "ck_automation_steps_role"
_KIND_SUBTYPE_CHECK = "ck_automation_blocks_kind_subtype"

_OLD_KIND_EXPR = "kind IN ('trigger', 'condition', 'action', 'delivery')"
_NEW_KIND_EXPR = "kind IN ('trigger', 'condition', 'action', 'delivery', 'for_each')"

_OLD_ROLE_EXPR = "role IN ('trigger', 'condition', 'action', 'delivery')"
_NEW_ROLE_EXPR = "role IN ('trigger', 'condition', 'action', 'delivery', 'for_each')"

_OLD_KIND_SUBTYPE_EXPR = (
    "(kind = 'trigger' AND subtype IN ('scheduled', 'webhook')) "
    "OR (kind = 'action' AND subtype IN ('ai_step')) "
    "OR (kind = 'delivery' AND subtype IN ('chat', 'webhook'))"
)
_NEW_KIND_SUBTYPE_EXPR = (
    "(kind = 'trigger' AND subtype IN ('scheduled', 'webhook')) "
    "OR (kind = 'action' AND subtype IN ('ai_step')) "
    "OR (kind = 'delivery' AND subtype IN ('chat', 'webhook')) "
    "OR (kind = 'condition' AND subtype IN ('expression')) "
    "OR (kind = 'for_each' AND subtype IN ('for_each'))"
)


def upgrade() -> None:
    # -------------------------------------------------------------------
    # 1. Widen kind / role / (kind,subtype) CHECKs.
    # -------------------------------------------------------------------
    op.drop_constraint(_KIND_SUBTYPE_CHECK, _BLOCKS, type_="check")

    op.drop_constraint(_KIND_CHECK, _BLOCKS, type_="check")
    op.create_check_constraint(_KIND_CHECK, _BLOCKS, _NEW_KIND_EXPR)

    op.drop_constraint(_ROLE_CHECK, _STEPS, type_="check")
    op.create_check_constraint(_ROLE_CHECK, _STEPS, _NEW_ROLE_EXPR)

    op.create_check_constraint(_KIND_SUBTYPE_CHECK, _BLOCKS, _NEW_KIND_SUBTYPE_EXPR)

    # -------------------------------------------------------------------
    # 2. NEW automation_paths.
    # -------------------------------------------------------------------
    op.create_table(
        _PATHS,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "automation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("automations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "condition_step_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("automation_steps.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("outcome_key", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("color", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index("ix_automation_paths_automation_id", _PATHS, ["automation_id"])
    op.create_unique_constraint(
        "uq_automation_paths_condition_step_outcome",
        _PATHS,
        ["condition_step_id", "outcome_key"],
    )

    # -------------------------------------------------------------------
    # 3. NEW automation_edges (must follow automation_paths — composite FK).
    # -------------------------------------------------------------------
    op.create_table(
        _EDGES,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "automation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("automations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "from_step_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("automation_steps.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "to_step_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("automation_steps.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("outcome_key", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index("ix_automation_edges_automation_id", _EDGES, ["automation_id"])
    op.create_unique_constraint(
        "uq_automation_edges_from_to_outcome",
        _EDGES,
        ["from_step_id", "to_step_id", "outcome_key"],
        # NULLS NOT DISTINCT (PG15+): treat two NULL outcome_keys as EQUAL, so a
        # duplicate *plain* edge (both outcome_key NULL) between the same two
        # steps is rejected too — not just duplicate branch edges. Without this
        # a plain A→B edge could be inserted twice (Postgres's default treats
        # NULL as distinct). DB-enforced rather than trusting app-layer.
        postgresql_nulls_not_distinct=True,
    )
    op.create_check_constraint(
        "ck_automation_edges_no_self_loop", _EDGES, "from_step_id <> to_step_id"
    )
    # Composite FK — branch integrity. MATCH SIMPLE (Postgres default): a row
    # with outcome_key IS NULL is not checked against this FK at all, so a
    # plain (non-branch) edge is unconstrained by design.
    op.create_foreign_key(
        "fk_automation_edges_outcome_path",
        _EDGES,
        _PATHS,
        ["from_step_id", "outcome_key"],
        ["condition_step_id", "outcome_key"],
    )

    # -------------------------------------------------------------------
    # 4. automation_steps additive columns.
    # -------------------------------------------------------------------
    op.add_column(
        _STEPS, sa.Column("container_step_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.create_foreign_key(
        "fk_automation_steps_container_step_id",
        _STEPS,
        _STEPS,
        ["container_step_id"],
        ["id"],
        ondelete="CASCADE",
    )

    op.add_column(_STEPS, sa.Column("output_key", sa.Text(), nullable=True))
    op.create_unique_constraint(
        "uq_automation_steps_automation_output_key", _STEPS, ["automation_id", "output_key"]
    )

    op.add_column(_STEPS, sa.Column("next_run_at", sa.TIMESTAMP(timezone=True), nullable=True))
    op.create_index("ix_automation_steps_next_run_at", _STEPS, ["next_run_at"])

    # -------------------------------------------------------------------
    # 5. Webhook sidecars — re-key to step_id.
    # -------------------------------------------------------------------
    op.add_column(
        _TRIGGER_WEBHOOKS, sa.Column("step_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.create_foreign_key(
        "fk_automation_trigger_webhooks_step_id",
        _TRIGGER_WEBHOOKS,
        _STEPS,
        ["step_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_unique_constraint(
        "uq_automation_trigger_webhooks_step_id", _TRIGGER_WEBHOOKS, ["step_id"]
    )
    op.execute(
        f"""
        UPDATE {_TRIGGER_WEBHOOKS} atw
        SET step_id = (
            SELECT s.id FROM {_STEPS} s
            WHERE s.automation_id = atw.automation_id AND s.role = 'trigger'
            ORDER BY s.position
            LIMIT 1
        )
        """
    )
    op.drop_constraint(
        "automation_trigger_webhooks_automation_id_key", _TRIGGER_WEBHOOKS, type_="unique"
    )

    op.add_column(
        _DELIVERY_WEBHOOKS, sa.Column("step_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.create_foreign_key(
        "fk_automation_delivery_webhooks_step_id",
        _DELIVERY_WEBHOOKS,
        _STEPS,
        ["step_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_unique_constraint(
        "uq_automation_delivery_webhooks_step_id", _DELIVERY_WEBHOOKS, ["step_id"]
    )
    op.execute(
        f"""
        UPDATE {_DELIVERY_WEBHOOKS} adw
        SET step_id = (
            SELECT s.id FROM {_STEPS} s
            WHERE s.automation_id = adw.automation_id AND s.role = 'delivery'
            ORDER BY s.position
            LIMIT 1
        )
        """
    )
    op.drop_constraint(
        "automation_delivery_webhooks_automation_id_key", _DELIVERY_WEBHOOKS, type_="unique"
    )

    # Log (not fail) any webhook rows that could not be re-keyed — a row
    # whose automation has no matching trigger/delivery step, which should
    # not happen in practice but is not a reason to block the migration.
    conn = op.get_bind()
    orphan_trigger = conn.execute(
        sa.text(f"SELECT count(*) FROM {_TRIGGER_WEBHOOKS} WHERE step_id IS NULL")
    ).scalar_one()
    if orphan_trigger:
        logger.warning(
            "%s automation_trigger_webhooks row(s) left with step_id=NULL "
            "(no matching trigger step found at backfill time)",
            orphan_trigger,
        )
    orphan_delivery = conn.execute(
        sa.text(f"SELECT count(*) FROM {_DELIVERY_WEBHOOKS} WHERE step_id IS NULL")
    ).scalar_one()
    if orphan_delivery:
        logger.warning(
            "%s automation_delivery_webhooks row(s) left with step_id=NULL "
            "(no matching delivery step found at backfill time)",
            orphan_delivery,
        )

    # -------------------------------------------------------------------
    # 6. Backfill automations.next_run_at onto each trigger step's
    #    next_run_at. automations.next_run_at is left untouched — the old
    #    scheduler keeps reading it exclusively.
    # -------------------------------------------------------------------
    op.execute(
        f"""
        UPDATE {_STEPS} s
        SET next_run_at = a.next_run_at
        FROM {_AUTOMATIONS} a
        WHERE s.automation_id = a.id AND s.role = 'trigger'
        """
    )


def downgrade() -> None:
    # Reverse of upgrade.

    # 6. No-op to reverse (next_run_at backfill is additive data copy;
    #    dropping the column in step 4's reversal below removes it).

    # 5. Webhook sidecars — restore UNIQUE(automation_id), drop step_id.
    op.create_unique_constraint(
        "automation_delivery_webhooks_automation_id_key", _DELIVERY_WEBHOOKS, ["automation_id"]
    )
    op.drop_constraint(
        "uq_automation_delivery_webhooks_step_id", _DELIVERY_WEBHOOKS, type_="unique"
    )
    op.drop_constraint(
        "fk_automation_delivery_webhooks_step_id", _DELIVERY_WEBHOOKS, type_="foreignkey"
    )
    op.drop_column(_DELIVERY_WEBHOOKS, "step_id")

    op.create_unique_constraint(
        "automation_trigger_webhooks_automation_id_key", _TRIGGER_WEBHOOKS, ["automation_id"]
    )
    op.drop_constraint("uq_automation_trigger_webhooks_step_id", _TRIGGER_WEBHOOKS, type_="unique")
    op.drop_constraint(
        "fk_automation_trigger_webhooks_step_id", _TRIGGER_WEBHOOKS, type_="foreignkey"
    )
    op.drop_column(_TRIGGER_WEBHOOKS, "step_id")

    # 4. automation_steps additive columns.
    op.drop_index("ix_automation_steps_next_run_at", table_name=_STEPS)
    op.drop_column(_STEPS, "next_run_at")

    op.drop_constraint("uq_automation_steps_automation_output_key", _STEPS, type_="unique")
    op.drop_column(_STEPS, "output_key")

    op.drop_constraint("fk_automation_steps_container_step_id", _STEPS, type_="foreignkey")
    op.drop_column(_STEPS, "container_step_id")

    # 3. automation_edges.
    op.drop_table(_EDGES)

    # 2. automation_paths.
    op.drop_table(_PATHS)

    # 1. Narrow kind / role / (kind,subtype) CHECKs back.
    op.drop_constraint(_KIND_SUBTYPE_CHECK, _BLOCKS, type_="check")

    op.drop_constraint(_ROLE_CHECK, _STEPS, type_="check")
    op.create_check_constraint(_ROLE_CHECK, _STEPS, _OLD_ROLE_EXPR)

    op.drop_constraint(_KIND_CHECK, _BLOCKS, type_="check")
    op.create_check_constraint(_KIND_CHECK, _BLOCKS, _OLD_KIND_EXPR)

    op.create_check_constraint(_KIND_SUBTYPE_CHECK, _BLOCKS, _OLD_KIND_SUBTYPE_EXPR)
