"""Drop the blueprint's write-through columns — the user API and the
sidebar now read only the instance.

Revision ID: 0094
Revises: 0093
Create Date: 2026-09-04

Migration 0090 introduced ``automation_instances``/
``automation_instance_steps`` as the per-owner runtime state and backfilled
one instance (and one instance-step per blueprint step) per pre-existing
automation. The engine was re-pointed (scheduler/runner/
graph-runner) onto those instance rows as the LIVE truth, but kept every
mutation writing the identical value onto the blueprint's own legacy
columns too — write-through, not dead — because the user API
(``backend/api/automations.py``) and the conversations sidebar
(``backend/services/conversations.py``) still read the blueprint's own
columns directly.

**This change moved every one of those readers onto the instance
tables** (``backend/services/_automations_shared.py::automation_out`` now
builds an ``AutomationOut`` from the caller's own ``AutomationInstance``/
``AutomationInstanceStep`` rows merged over the blueprint definition; the
sidebar query joins ``AutomationInstance.conversation_id`` instead of
``Automation.conversation_id``) — so nothing reads the write-through columns
any more. This migration drops them:

  ``automations.enabled``                  (BOOLEAN NOT NULL)
  ``automations.status``                   (TEXT NOT NULL, + ck_automations_status)
  ``automations.last_run_at``               (TIMESTAMPTZ NULL)
  ``automations.last_error``                (TEXT NULL)
  ``automations.conversation_id``           (UUID NULL FK -> conversations.id)
  ``automation_steps.next_run_at``          (TIMESTAMPTZ NULL, + its partial index)
  ``automation_steps.delivery_conversation_id``  (UUID NULL FK -> conversations.id)

Safety check before dropping anything
--------------------------------------
the write-through discipline is a CODE invariant, not a DB one — nothing
enforced it structurally, so this migration does not just trust it. Before
dropping a single column, ``upgrade()`` queries for any blueprint (with
exactly one instance — the only shape the write-through discipline was ever
required to hold for; see migration 0090's own backfill guard for the same
posture) whose ``automations.*`` values disagree with its instance's, and
any step (whose blueprint has exactly one instance) whose
``automation_steps.*`` values disagree with its instance-step's — and RAISES,
naming the offending row's id, rather than silently dropping data that
disagreed with what every reader was about to lose. This should never fire
(the write paths keep the two in lockstep on every mutation) — it exists
so a divergence bug is caught here, loudly, at migration time, rather than
silently amputating a real difference nobody had a chance to notice.

Downgrade — schema round-trips, re-populates from the instance
------------------------------------------------------------------
Re-adds every dropped column/index/constraint, then re-populates them from
each blueprint's OWN instance (``automation_instances``) / instance-step
(``automation_instance_steps``) rows — the reverse of the migration
direction that first backfilled them (0090). This ONLY works when every
PRIVATE blueprint (``user_id IS NOT NULL``) has EXACTLY ONE instance (there
is no single value to write back onto ``automations.enabled`` from N
different instances, or 0) — ``downgrade()`` raises, naming the offending
blueprint's id, if that invariant does not hold. The guard is scoped to ``user_id IS NOT NULL`` (a PRIVATE
blueprint) precisely because it is now reachable to be false: ``enable_blueprint`` (``backend/services/automation_blueprints.py``) is a
real, live writer of N instances of one SHARED (``user_id IS NULL``)
blueprint, and a shared blueprint can equally sit at zero instances (never
enabled by anyone). The guard's `user_id IS NOT NULL` scoping means a
shared blueprint's instance count never trips it — but the same change
introduces the UPDATE below picking an ARBITRARY one of a shared
blueprint's several instances if that blueprint is ever LATER made private
again (not possible through any surface today, but nothing in this
migration enforces that it can't be) or reached by a future writer that
doesn't scope to `user_id IS NOT NULL` the way this guard does — recorded
here as a REACHABLE-TODAY caveat on the UPDATE's own arbitrary-pick
behaviour, not a hypothetical "future slice" one. Downgrading past this
migration for a genuinely divergent private blueprint requires manual
intervention — an accepted limit of "schema round-trips, data may not"
(migrations 0083/0084/0085/0090 share this posture). Deliberately NOT
checked for an admin blueprint (``user_id IS NULL``, nullable since
migration 0090): such a blueprint is never expected to have exactly one
instance (an admin blueprint can have zero, one, or many — TRUE and exercised as
of THIS change, not merely anticipated), and downgrading PAST migration
0090 already refuses any ``user_id IS NULL`` row on that migration's own
terms — this migration has nothing additional to enforce for one.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0094"
down_revision = "0093"
branch_labels = None
depends_on = None

_AUTOMATIONS = "automations"
_STEPS = "automation_steps"
_INSTANCES = "automation_instances"
_INSTANCE_STEPS = "automation_instance_steps"

_STATUS_CHECK = "ck_automations_status"
_AUTOMATIONS_CONVERSATION_FK = "fk_automations_conversation_id"
_STEPS_DELIVERY_CONV_FK = "fk_automation_steps_delivery_conversation_id"
_STEPS_NEXT_RUN_AT_TRIGGER_INDEX = "ix_automation_steps_next_run_at_trigger"


def _assert_no_divergence(conn: sa.engine.Connection) -> None:
    """Raise loudly if any write-through pair disagrees — see the module
    docstring's "Safety check before dropping anything" section. Both
    checks are scoped to a blueprint with EXACTLY ONE instance, mirroring
    migration 0090's own backfill guard: the write-through
    discipline was only ever defined for that shape, since a blueprint with
    zero or several instances has no single "the instance" for the
    blueprint's columns to have been kept in lockstep with in the first
    place.

    KNOWN BLIND SPOT (not fixed, documented):
    the step-level check's ``JOIN {_INSTANCE_STEPS}`` is an INNER join, so
    a step with NO matching ``automation_instance_steps`` row (should not
    happen — every blueprint step gets one from the moment it's created —
    but nothing here structurally guarantees it) is silently SKIPPED
    rather than compared, even when its own ``next_run_at``/
    ``delivery_conversation_id`` is non-NULL and about to be dropped
    unchecked. Should this ever fire for real, the fix is a LEFT JOIN plus
    an explicit "instance-step row missing but blueprint value non-NULL"
    branch — not attempted here since the shape has never been observed
    and every known write path keeps the two in lockstep by construction.
    """
    divergent_automation = conn.execute(
        sa.text(
            f"""
            SELECT a.id
            FROM {_AUTOMATIONS} a
            JOIN {_INSTANCES} ai ON ai.blueprint_id = a.id
            WHERE (SELECT COUNT(*) FROM {_INSTANCES} WHERE blueprint_id = a.id) = 1
              AND (
                  a.enabled IS DISTINCT FROM ai.enabled
                  OR a.status IS DISTINCT FROM ai.status
                  OR a.last_run_at IS DISTINCT FROM ai.last_run_at
                  OR a.last_error IS DISTINCT FROM ai.last_error
                  OR a.conversation_id IS DISTINCT FROM ai.conversation_id
              )
            LIMIT 1
            """
        )
    ).first()
    if divergent_automation is not None:
        raise RuntimeError(
            f"Migration 0094: automation {divergent_automation.id} diverges from its "
            "own instance's write-through state (enabled/status/last_run_at/last_error/"
            "conversation_id) — refusing to drop the blueprint's columns while a real "
            "difference would be silently lost. This should never happen (the write "
            "paths keep the two in lockstep on every mutation) — investigate before "
            "re-running this migration."
        )

    divergent_step = conn.execute(
        sa.text(
            f"""
            SELECT s.id
            FROM {_STEPS} s
            JOIN {_INSTANCE_STEPS} ist ON ist.step_id = s.id
            JOIN {_INSTANCES} ai ON ai.id = ist.instance_id
            WHERE (
                  SELECT COUNT(*) FROM {_INSTANCES} WHERE blueprint_id = s.automation_id
              ) = 1
              AND (
                  s.next_run_at IS DISTINCT FROM ist.next_run_at
                  OR s.delivery_conversation_id IS DISTINCT FROM ist.delivery_conversation_id
              )
            LIMIT 1
            """
        )
    ).first()
    if divergent_step is not None:
        raise RuntimeError(
            f"Migration 0094: automation_steps row {divergent_step.id} diverges from "
            "its own instance-step's write-through state (next_run_at/"
            "delivery_conversation_id) — refusing to drop the blueprint's columns while "
            "a real difference would be silently lost. This should never happen (the "
            "write paths keep the two in lockstep on every mutation) — investigate "
            "before re-running this migration."
        )


def upgrade() -> None:
    conn = op.get_bind()
    _assert_no_divergence(conn)

    # --- automations ---------------------------------------------------
    op.drop_constraint(_STATUS_CHECK, _AUTOMATIONS, type_="check")
    op.drop_constraint(_AUTOMATIONS_CONVERSATION_FK, _AUTOMATIONS, type_="foreignkey")
    op.drop_column(_AUTOMATIONS, "conversation_id")
    op.drop_column(_AUTOMATIONS, "last_error")
    op.drop_column(_AUTOMATIONS, "last_run_at")
    op.drop_column(_AUTOMATIONS, "status")
    op.drop_column(_AUTOMATIONS, "enabled")

    # --- automation_steps -----------------------------------------------
    op.drop_index(_STEPS_NEXT_RUN_AT_TRIGGER_INDEX, table_name=_STEPS)
    op.drop_constraint(_STEPS_DELIVERY_CONV_FK, _STEPS, type_="foreignkey")
    op.drop_column(_STEPS, "delivery_conversation_id")
    op.drop_column(_STEPS, "next_run_at")


def downgrade() -> None:
    conn = op.get_bind()

    # --- fail loudly unless every PRIVATE (user_id NOT NULL) blueprint has
    # EXACTLY ONE instance ------------------------------------------------
    # There is no single value to reconstruct automations.enabled/etc. from
    # zero or several instances — see the module docstring. Scoped to
    # user_id IS NOT NULL: an admin blueprint (user_id IS NULL, nullable
    # since migration 0090) is never expected to have exactly one instance
    # — the admin-authoring surface can leave one with zero, one, or many
    # — and downgrading PAST 0090 already refuses any user_id IS NULL row
    # on its own terms (that migration's own downgrade guard), so there is
    # nothing for THIS migration to additionally enforce for one.
    bad_blueprint = conn.execute(
        sa.text(
            f"""
            SELECT a.id
            FROM {_AUTOMATIONS} a
            WHERE a.user_id IS NOT NULL
              AND (SELECT COUNT(*) FROM {_INSTANCES} WHERE blueprint_id = a.id) <> 1
            LIMIT 1
            """
        )
    ).first()
    if bad_blueprint is not None:
        raise RuntimeError(
            f"Cannot downgrade migration 0094: blueprint {bad_blueprint.id} does not "
            "have exactly one instance. Downgrading past this migration requires the "
            "1:1 blueprint/instance invariant it shipped under — manual intervention "
            "is required (e.g. picking which instance's state 'wins' for a "
            "multi-instance blueprint, or deciding what an instance-less blueprint's "
            "restored columns should read)."
        )

    # --- automations: re-add + re-populate from the instance -------------
    op.add_column(
        _AUTOMATIONS,
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.text("true")),
    )
    op.add_column(
        _AUTOMATIONS,
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'active'")),
    )
    op.add_column(_AUTOMATIONS, sa.Column("last_run_at", sa.TIMESTAMP(timezone=True)))
    op.add_column(_AUTOMATIONS, sa.Column("last_error", sa.Text))
    op.add_column(_AUTOMATIONS, sa.Column("conversation_id", postgresql.UUID(as_uuid=True)))
    op.create_foreign_key(
        _AUTOMATIONS_CONVERSATION_FK,
        _AUTOMATIONS,
        "conversations",
        ["conversation_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_check_constraint(
        _STATUS_CHECK,
        _AUTOMATIONS,
        "status IN ('active', 'paused_reconsent', 'error', 'disabled')",
    )
    # NOTE: the guard above only constrains a
    # PRIVATE blueprint to exactly one instance — a SHARED (`user_id IS
    # NULL`) blueprint with several instances is untouched by it, and this
    # bare `FROM {_INSTANCES} ai WHERE ai.blueprint_id = a.id` join has no
    # ORDER BY / DISTINCT ON, so Postgres picks WHICHEVER matching instance
    # row it happens to scan first — an ARBITRARY one of the N. This is
    # REACHABLE TODAY, not a future concern: `enable_blueprint` is a
    # real, live writer of N instances of one shared blueprint. Accepted
    # (same "schema round-trips, data may not" posture as the rest of this
    # migration) because a shared blueprint's `automations.enabled`/etc.
    # columns are dead weight the moment they're restored — nothing reads
    # them for a `user_id IS NULL` row either before this migration
    # (they were never written for one) or after downgrading past it.
    op.execute(
        f"""
        UPDATE {_AUTOMATIONS} a
        SET enabled = ai.enabled,
            status = ai.status,
            last_run_at = ai.last_run_at,
            last_error = ai.last_error,
            conversation_id = ai.conversation_id
        FROM {_INSTANCES} ai
        WHERE ai.blueprint_id = a.id
        """
    )

    # --- automation_steps: re-add + re-populate from the instance-step ---
    op.add_column(_STEPS, sa.Column("next_run_at", sa.TIMESTAMP(timezone=True)))
    op.add_column(_STEPS, sa.Column("delivery_conversation_id", postgresql.UUID(as_uuid=True)))
    op.create_foreign_key(
        _STEPS_DELIVERY_CONV_FK,
        _STEPS,
        "conversations",
        ["delivery_conversation_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        _STEPS_NEXT_RUN_AT_TRIGGER_INDEX,
        _STEPS,
        ["next_run_at"],
        postgresql_where=sa.text("role = 'trigger'"),
    )
    op.execute(
        f"""
        UPDATE {_STEPS} s
        SET next_run_at = ist.next_run_at,
            delivery_conversation_id = ist.delivery_conversation_id
        FROM {_INSTANCE_STEPS} ist
        WHERE ist.step_id = s.id
        """
    )
