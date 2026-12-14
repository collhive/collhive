"""Move per-automation runtime state onto the step that owns it.

Revision ID: 0078
Revises: 0077
Create Date: 2026-08-14

The additive, unwired DAG executor came first. THIS
migration re-keys the two pieces of per-automation RUNTIME STATE that the
graph model needs scoped per-STEP rather than per-automation — the scheduler
cursor and the "single"-mode delivery conversation — onto ``automation_steps``,
and drops the old automation-level columns. The OLD linear runner/scheduler
are rewritten (in the same commit, application code — not this migration) to
read/write the new step-level columns, so this change is BEHAVIOUR-NEUTRAL:
same automations, same runs, same order, same results. The DAG executor
(``backend/automations/graph_runner.py``) stays unwired here.

Changes
-------
1. ``automation_steps.delivery_conversation_id`` — nullable UUID FK ->
   conversations.id, ON DELETE SET NULL (mirrors the pre-existing
   ``automations.delivery_conversation_id`` exactly — see migration 0070).
   Populated only on DELIVERY-role steps, only when that step's block uses
   ``conversation_mode='single'`` (N deliveries must not
   collide on one thread once the graph model allows more than one).

2. Re-backfill ``automation_steps.next_run_at`` from ``automations.next_run_at``
   for every TRIGGER step. Migration 0076 already did this backfill once, but
   ``automations.next_run_at`` could have drifted since then (every
   create/PATCH/resume/enable/disable in ``backend/api/automations.py`` only
   wrote the automation-level column until this migration's application-code
   companion change) — so this re-backfill is NOT redundant, it is what makes
   the step-level column authoritative before automations.next_run_at is
   dropped below. This backfill is made AUTHORITATIVE over every trigger row,
   not just the lowest-position one: the deterministic tie-break (lowest
   ``position``) gets the automation's live value, and every OTHER trigger
   step on that automation is explicitly set to NULL. Without the NULL-out,
   an automation with >1 trigger step would leave its extra trigger rows
   holding whatever stale value 0076's original (untie-broken-on-write)
   backfill wrote at its deploy date — which the new step-grain claim query
   would then pick up as immediately due. 0076's own backfill (upgrade step
   6, unconditional on ALL trigger rows, no tie-break) is exactly what left
   that stale state behind; this migration is what fixes it.

3. Backfill ``automation_steps.delivery_conversation_id`` from
   ``automations.delivery_conversation_id`` onto each automation's DELIVERY
   step (deterministic: lowest ``position`` if somehow >1).

4. DROP ``automations.next_run_at`` (+ its index) and
   ``automations.delivery_conversation_id`` (+ its FK) — the old scheduler
   claim column and the old delivery-conversation column no longer exist;
   every reader/writer moves to the step-level columns (application-code
   change, same commit).

5. Supersede the plain ``ix_automation_steps_next_run_at`` index (migration
   0076) with a partial index scoped to ``role = 'trigger'`` — the exact
   shape of the new scheduler claim query (``WHERE role='trigger' AND
   next_run_at <= now()``); non-trigger steps never populate this column, so
   a blanket index wasted space on rows the scheduler never reads.

Reversible: downgrade re-adds both ``automations`` columns, copies the
values back from the steps (trigger step's ``next_run_at`` -> automation's;
delivery step's ``delivery_conversation_id`` -> automation's; same
deterministic lowest-``position`` tie-break), restores the plain
``ix_automation_steps_next_run_at`` index, and drops
``automation_steps.delivery_conversation_id`` + the partial trigger index.
Since only the lowest-position trigger/delivery step's value has a home in
the single automations-level column, a value living on any OTHER trigger or
delivery step is dropped by the copy-back — downgrade logs (does not fail
on) a count of such rows, mirroring 0076's orphan-count style for its
webhook-sidecar backfill. Verified up -> down -> up clean.
"""

import logging

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0078"
down_revision = "0077"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_AUTOMATIONS = "automations"
_STEPS = "automation_steps"

_NEXT_RUN_AT_COL = "next_run_at"
_DELIVERY_CONV_COL = "delivery_conversation_id"

_AUTOMATIONS_NEXT_RUN_AT_INDEX = "ix_automations_next_run_at"
_AUTOMATIONS_DELIVERY_CONV_FK = "fk_automations_delivery_conversation_id"

_STEPS_DELIVERY_CONV_FK = "fk_automation_steps_delivery_conversation_id"
_STEPS_NEXT_RUN_AT_PLAIN_INDEX = "ix_automation_steps_next_run_at"
_STEPS_NEXT_RUN_AT_TRIGGER_INDEX = "ix_automation_steps_next_run_at_trigger"


def upgrade() -> None:
    # -------------------------------------------------------------------
    # 1. automation_steps.delivery_conversation_id.
    # -------------------------------------------------------------------
    op.add_column(
        _STEPS,
        sa.Column(_DELIVERY_CONV_COL, postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        _STEPS_DELIVERY_CONV_FK,
        _STEPS,
        "conversations",
        [_DELIVERY_CONV_COL],
        ["id"],
        ondelete="SET NULL",
    )

    # -------------------------------------------------------------------
    # 2. Re-backfill automation_steps.next_run_at from automations.next_run_at.
    #    NOT redundant with 0076's one-time backfill; automations.next_run_at
    #    may have drifted since then. AUTHORITATIVE over every trigger row on
    #    the automation (not just the lowest-position one): the tie-break
    #    winner gets the automation's live value, every OTHER trigger step is
    #    explicitly NULLed out — otherwise it would keep whatever stale value
    #    0076's untie-broken backfill wrote at its deploy date, which the new
    #    step-grain claim query (WHERE role='trigger' AND next_run_at <= now())
    #    would then pick up as immediately due.
    # -------------------------------------------------------------------
    op.execute(
        f"""
        UPDATE {_STEPS} s
        SET next_run_at = CASE
            WHEN s.id = (
                SELECT s2.id FROM {_STEPS} s2
                WHERE s2.automation_id = a.id AND s2.role = 'trigger'
                ORDER BY s2.position
                LIMIT 1
            ) THEN a.next_run_at
            ELSE NULL
        END
        FROM {_AUTOMATIONS} a
        WHERE s.automation_id = a.id
          AND s.role = 'trigger'
        """
    )

    # -------------------------------------------------------------------
    # 3. Backfill automation_steps.delivery_conversation_id from
    #    automations.delivery_conversation_id (the delivery step, lowest
    #    position if >1).
    # -------------------------------------------------------------------
    op.execute(
        f"""
        UPDATE {_STEPS} s
        SET delivery_conversation_id = a.delivery_conversation_id
        FROM {_AUTOMATIONS} a
        WHERE s.automation_id = a.id
          AND s.role = 'delivery'
          AND a.delivery_conversation_id IS NOT NULL
          AND s.id = (
              SELECT s2.id FROM {_STEPS} s2
              WHERE s2.automation_id = a.id AND s2.role = 'delivery'
              ORDER BY s2.position
              LIMIT 1
          )
        """
    )

    # -------------------------------------------------------------------
    # 4. Drop automations.next_run_at + automations.delivery_conversation_id.
    # -------------------------------------------------------------------
    op.drop_index(_AUTOMATIONS_NEXT_RUN_AT_INDEX, table_name=_AUTOMATIONS)
    op.drop_column(_AUTOMATIONS, _NEXT_RUN_AT_COL)

    op.drop_constraint(_AUTOMATIONS_DELIVERY_CONV_FK, _AUTOMATIONS, type_="foreignkey")
    op.drop_column(_AUTOMATIONS, _DELIVERY_CONV_COL)

    # -------------------------------------------------------------------
    # 5. Supersede the plain next_run_at index with a partial one scoped to
    #    role='trigger' (the scheduler's new claim-query shape).
    # -------------------------------------------------------------------
    op.drop_index(_STEPS_NEXT_RUN_AT_PLAIN_INDEX, table_name=_STEPS)
    op.create_index(
        _STEPS_NEXT_RUN_AT_TRIGGER_INDEX,
        _STEPS,
        [_NEXT_RUN_AT_COL],
        postgresql_where=sa.text("role = 'trigger'"),
    )


def downgrade() -> None:
    # Reverse of upgrade.

    # 5. Restore the plain next_run_at index.
    op.drop_index(_STEPS_NEXT_RUN_AT_TRIGGER_INDEX, table_name=_STEPS)
    op.create_index(_STEPS_NEXT_RUN_AT_PLAIN_INDEX, _STEPS, [_NEXT_RUN_AT_COL])

    # 4. Re-add automations.next_run_at + automations.delivery_conversation_id.
    op.add_column(
        _AUTOMATIONS,
        sa.Column(_NEXT_RUN_AT_COL, sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.create_index(_AUTOMATIONS_NEXT_RUN_AT_INDEX, _AUTOMATIONS, [_NEXT_RUN_AT_COL])

    op.add_column(
        _AUTOMATIONS,
        sa.Column(_DELIVERY_CONV_COL, postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        _AUTOMATIONS_DELIVERY_CONV_FK,
        _AUTOMATIONS,
        "conversations",
        [_DELIVERY_CONV_COL],
        ["id"],
        ondelete="SET NULL",
    )

    # Copy the values back from the steps (deterministic lowest-position
    # tie-break, mirroring the upgrade's backfill).
    op.execute(
        f"""
        UPDATE {_AUTOMATIONS} a
        SET next_run_at = s.next_run_at
        FROM {_STEPS} s
        WHERE s.automation_id = a.id
          AND s.role = 'trigger'
          AND s.id = (
              SELECT s2.id FROM {_STEPS} s2
              WHERE s2.automation_id = a.id AND s2.role = 'trigger'
              ORDER BY s2.position
              LIMIT 1
          )
        """
    )
    op.execute(
        f"""
        UPDATE {_AUTOMATIONS} a
        SET delivery_conversation_id = s.delivery_conversation_id
        FROM {_STEPS} s
        WHERE s.automation_id = a.id
          AND s.role = 'delivery'
          AND s.delivery_conversation_id IS NOT NULL
          AND s.id = (
              SELECT s2.id FROM {_STEPS} s2
              WHERE s2.automation_id = a.id AND s2.role = 'delivery'
              ORDER BY s2.position
              LIMIT 1
          )
        """
    )

    # Log (not fail) any step-level values that could not be mapped back to
    # the single automations-level column — only the lowest-position
    # trigger/delivery step's value has a home there, so a value living on
    # any OTHER trigger or delivery step (e.g. an automation with >1 trigger
    # or >1 delivery step) is silently dropped by the copy-back UPDATEs
    # above. Mirrors 0076's orphan-count style for its webhook-sidecar
    # backfill — not a reason to fail the migration, but worth knowing.
    conn = op.get_bind()
    orphan_next_run_at = conn.execute(
        sa.text(
            f"""
            SELECT count(*) FROM {_STEPS} s
            WHERE s.role = 'trigger'
              AND s.next_run_at IS NOT NULL
              AND s.id <> (
                  SELECT s2.id FROM {_STEPS} s2
                  WHERE s2.automation_id = s.automation_id AND s2.role = 'trigger'
                  ORDER BY s2.position
                  LIMIT 1
              )
            """
        )
    ).scalar_one()
    if orphan_next_run_at:
        logger.warning(
            "%s automation_steps.next_run_at value(s) on non-owning trigger "
            "step(s) dropped on downgrade (only the lowest-position trigger "
            "step's value is copied back to automations.next_run_at)",
            orphan_next_run_at,
        )

    orphan_delivery_conv = conn.execute(
        sa.text(
            f"""
            SELECT count(*) FROM {_STEPS} s
            WHERE s.role = 'delivery'
              AND s.delivery_conversation_id IS NOT NULL
              AND s.id <> (
                  SELECT s2.id FROM {_STEPS} s2
                  WHERE s2.automation_id = s.automation_id AND s2.role = 'delivery'
                  ORDER BY s2.position
                  LIMIT 1
              )
            """
        )
    ).scalar_one()
    if orphan_delivery_conv:
        logger.warning(
            "%s automation_steps.delivery_conversation_id value(s) on "
            "non-owning delivery step(s) dropped on downgrade (only the "
            "lowest-position delivery step's value is copied back to "
            "automations.delivery_conversation_id)",
            orphan_delivery_conv,
        )

    # 1. Drop automation_steps.delivery_conversation_id.
    op.drop_constraint(_STEPS_DELIVERY_CONV_FK, _STEPS, type_="foreignkey")
    op.drop_column(_STEPS, _DELIVERY_CONV_COL)
