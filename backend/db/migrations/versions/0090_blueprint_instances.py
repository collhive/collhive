"""Blueprint/instance schema + backfill, additive only.

Revision ID: 0090
Revises: 0089
Create Date: 2026-09-03

The maintainer locked four decisions on 2026-09-03 (all
"A"). This migration ships the SCHEMA half of two of them (the reference
model and run history), plus ``persona_automations``. **Zero behaviour change**: every existing
column stays and keeps being read exactly as today by
``backend/automations/scheduler.py``/``runner.py``/``graph_runner.py`` and
every ``backend/api/automations.py`` route — nothing added here is read by
any service/runner/scheduler/API yet. A later change re-points the
engine onto the new tables and is expected to drop what this migration
supersedes.

"Reference" model (literally)
-----------------------------
``automations`` becomes a BLUEPRINT (the shared definition — steps/edges/
paths): ``user_id`` becomes NULLABLE (NULL = an admin-authored, potentially
shared blueprint; non-NULL = a user's own private blueprint — the ONLY kind
that exists today, and every existing row keeps its ``user_id`` unchanged),
and a new ``published`` BOOLEAN gates an admin blueprint's visibility (the
"status pill" in the admin composer — meaningless, always ``false``,
for a private blueprint).

New ``automation_instances`` — one row per (blueprint, user) who has enabled
that blueprint, carrying the per-owner runtime state that used to live
directly on ``automations``: ``enabled``/``status``/``last_run_at``/
``last_error``/``conversation_id`` (the monitoring thread).
``UNIQUE(blueprint_id, user_id)`` — one instance per user per blueprint.
``blueprint_id`` is **ON DELETE RESTRICT** (mirrors
``automation_steps.block_id`` — a blueprint with live instances cannot be
deleted out from under them); ``user_id`` is **ON DELETE CASCADE**.

New ``automation_instance_steps`` — the SAME pattern migration 0078 pushed
onto ``automation_steps`` one level down (per-step scheduler cursor /
delivery thread, because a graph may have N triggers / N deliveries),
pushed one level down again now that N users can enable one shared
blueprint: per-(instance, step) ``params`` (the owner's overlay — the
blueprint's own ``automation_steps.params`` becomes the DEFAULTS),
``next_run_at`` (trigger steps only), ``delivery_conversation_id`` (delivery
steps only). ``UNIQUE(instance_id, step_id)``. Both FKs **CASCADE**.

Both new tables are storage only — see ``backend/db/models/automations.py``'s
``AutomationInstance``/``AutomationInstanceStep`` docstrings for the full
column-by-column rationale (kept there rather than duplicated here, per the
established documentation convention).

Run history lands here, not deferred
------------------------------------
New ``automation_runs`` (one row per executed run of an instance — the "one
dated thread per run") and ``automation_run_deliveries`` (which delivery
conversation(s) a run posted to — closes a real, standing gap:
``ConversationSummary.automation_id`` today reflects ONLY the always-on
monitoring thread, via ``services/conversations.py::list_conversations``'s
outer join on ``Automation.conversation_id`` — a ``per_run`` delivery
conversation, the DEFAULT delivery mode, is invisible to the sidebar today
and stays that way until a query is written against this new table).
``automation_runs.trigger`` reuses the existing three-value
``AutomationTrigger`` vocabulary (``scheduled | manual | webhook`` — already
used one level up, on ``audit_tool_calls.automation_trigger``);
``automation_runs.status`` uses a NEW vocabulary
(``running | success | error | rbac_denied | policy_blocked |
autonomy_denied | clarification | paused_reconsent``) — see
``backend.db.constants.AutomationRunStatus``'s docstring for the full,
checked-against-``graph_runner.py``'s-live-exception-matrix mapping and for
why this is neither a reuse of ``AuditStatus`` (per-CALL, not per-RUN) nor
of ``AutomationStatus`` (the coarse 4-value automation/instance lifecycle,
which collapses most of the matrix into one ``error`` value). Neither new
table has a writer yet (the backfill produces ZERO rows in either — there
is no historical run-start/run-finish boundary to reconstruct from
``audit_tool_calls``, which is per-call, not per-run); the engine is expected to
write ``automation_runs`` at run start and close it in the same ``finally``
that writes the ``audit_tool_calls`` row.

persona_automations
-------------------
New ``persona_automations`` — mirrors ``persona_skills`` (migration 0085)
exactly: an ATTACHMENT join, not ownership. ``UNIQUE(persona_id,
automation_id)``; both FKs CASCADE. No backfill (nothing attached a persona
to an automation before this table existed). See
``backend/db/models/personas.py``'s ``PersonaAutomation`` docstring.

Additive instance columns on the credential sidecars and audit
-------------------------------------------------------------------
``automation_trigger_webhooks.instance_id`` / ``automation_delivery_webhooks.
instance_id`` — nullable UUID FK -> ``automation_instances.id`` ON DELETE
CASCADE, added ALONGSIDE the kept ``automation_id`` (not replacing it — the engine change
makes ``instance_id`` authoritative and is expected to drop the old key).
``audit_tool_calls.automation_instance_id`` — nullable UUID FK ->
``automation_instances.id`` ON DELETE SET NULL, indexed, added alongside the
kept ``automation_id``. ``messages.automation_run_id`` (today a bare,
un-FK'd token) is deliberately NOT touched here — a later change turns it into
a real FK once the runner actually writes ``automation_runs`` rows.

Backfill — idempotent (``INSERT ... SELECT ... WHERE NOT EXISTS``, the
0083/0085 posture)
----------------------------------------------------------------------------
1. One ``automation_instances`` row per existing ``automations`` row —
   ``blueprint_id`` = the automation's own id, ``user_id`` copied verbatim
   (every existing row has a real, non-NULL ``user_id`` at backfill time —
   this migration is what FIRST makes the column nullable, so no existing
   row can already be NULL), ``enabled``/``status``/``last_run_at``/
   ``last_error``/``conversation_id`` all copied verbatim.
2. One ``automation_instance_steps`` row per existing ``automation_steps``
   row, joined to the instance backfilled in step 1 via
   ``step.automation_id = instance.blueprint_id`` — ``params``/
   ``next_run_at``/``delivery_conversation_id`` all copied verbatim (NOT
   cleared on the step — ``automation_steps`` keeps carrying them too, as
   the blueprint's defaults; for a private blueprint today, "the owner's
   values" and "the blueprint's defaults" are the same value, so the
   verbatim copy reproduces today's behaviour exactly).
3. ``instance_id`` set on both webhook sidecars and
   ``automation_instance_id`` set on ``audit_tool_calls``, both via the same
   ``automation_id -> instance.blueprint_id`` mapping backfilled in step 1
   (an UPDATE ... FROM, safe to re-run — the second run's WHERE clause still
   matches and re-writes the same value, which is what "idempotent" means
   for an UPDATE, as distinct from the INSERT ... WHERE NOT EXISTS idiom
   used for steps 1-2) — **guarded to blueprints with EXACTLY ONE backfilled
   instance** (``(SELECT COUNT(*) FROM automation_instances WHERE
   blueprint_id = ...) = 1``). Today every blueprint has exactly one (this migration
   backfills one instance per automation and nothing yet creates a second),
   so the guard changes nothing observable now; it exists because a
   FUTURE two-instance blueprint (the "N users share a blueprint" shape)
   would otherwise pick an ARBITRARY one of its instances via the bare
   ``i.blueprint_id = w.automation_id`` join with no further predicate to
   break the tie — non-deterministic per run, so re-running the backfill
   against such a blueprint could flip a sidecar's/audit row's
   ``instance_id`` between two different, both-valid instances on
   successive runs. That is not "idempotent" by any useful definition (the
   *value written* changes between runs, even though the *shape* of the
   write does not), so those three UPDATEs now skip a blueprint entirely
   once it has more than one instance, leaving idempotency intact for the
   case this migration can actually produce and declining to guess for one
   it can't.
``published`` stays ``false`` for every backfilled (private) blueprint —
nothing to compute; see the class docstring for why that's correct, not an
oversight.

Downgrade — schema round-trips, data may not
------------------------------------------------
Drops the new tables/columns in FK order. The ``automations.user_id``
nullable -> NOT NULL reversal is the one FAIL-LOUDLY step, mirroring
migration 0083's posture: if ANY row has ``user_id IS NULL`` at downgrade
time (meaning an admin blueprint was created after this migration shipped —
impossible today, since nothing yet writes one, but not impossible in
principle once a later slice adds that authoring surface), there is no
historically-valid value to backfill the historical NOT NULL constraint
with, so downgrade RAISES rather than silently fabricating an owner or
leaving the column not-NULL-safe under a schema that never allowed NULL.
Every dropped table/column is pure schema removal — this migration introduced no
reader that could have written anything a downgrade needs to preserve
beyond what upgrade's own backfill produced (and safe to lose, per the
consistently maintained "schema round-trips, data may not" posture —
migrations 0083/0084/0085). Verified up -> down -> up clean.
"""

import logging

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0090"
down_revision = "0089"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_AUTOMATIONS = "automations"
_STEPS = "automation_steps"
_INSTANCES = "automation_instances"
_INSTANCE_STEPS = "automation_instance_steps"
_RUNS = "automation_runs"
_RUN_DELIVERIES = "automation_run_deliveries"
_TRIGGER_WEBHOOKS = "automation_trigger_webhooks"
_DELIVERY_WEBHOOKS = "automation_delivery_webhooks"
_PERSONAS = "personas"
_PERSONA_AUTOMATIONS = "persona_automations"
_AUDIT_TOOL_CALLS = "audit_tool_calls"
_CONVERSATIONS = "conversations"
_USERS = "users"

_FK_INSTANCES_BLUEPRINT = "fk_automation_instances_blueprint_id"
_FK_INSTANCES_USER = "fk_automation_instances_user_id"
_FK_INSTANCES_CONVERSATION = "fk_automation_instances_conversation_id"
_UQ_INSTANCES_BLUEPRINT_USER = "uq_automation_instances_blueprint_user"
_CK_INSTANCES_STATUS = "ck_automation_instances_status"
_IX_INSTANCES_USER = "ix_automation_instances_user_id"

_FK_INSTANCE_STEPS_INSTANCE = "fk_automation_instance_steps_instance_id"
_FK_INSTANCE_STEPS_STEP = "fk_automation_instance_steps_step_id"
_FK_INSTANCE_STEPS_DELIVERY_CONV = "fk_automation_instance_steps_delivery_conversation_id"
_UQ_INSTANCE_STEPS_INSTANCE_STEP = "uq_automation_instance_steps_instance_step"
_IX_INSTANCE_STEPS_NEXT_RUN_AT = "ix_automation_instance_steps_next_run_at"

_FK_RUNS_INSTANCE = "fk_automation_runs_instance_id"
_CK_RUNS_TRIGGER = "ck_automation_runs_trigger"
_CK_RUNS_STATUS = "ck_automation_runs_status"
_IX_RUNS_INSTANCE_STARTED = "ix_automation_runs_instance_started"

_FK_RUN_DELIVERIES_RUN = "fk_automation_run_deliveries_run_id"
_FK_RUN_DELIVERIES_STEP = "fk_automation_run_deliveries_step_id"
_FK_RUN_DELIVERIES_CONVERSATION = "fk_automation_run_deliveries_conversation_id"
_UQ_RUN_DELIVERIES = "uq_automation_run_deliveries_run_step_conversation"

_FK_PERSONA_AUTOMATIONS_PERSONA = "fk_persona_automations_persona_id"
_FK_PERSONA_AUTOMATIONS_AUTOMATION = "fk_persona_automations_automation_id"
_UQ_PERSONA_AUTOMATIONS = "uq_persona_automations_persona_automation"

_FK_TRIGGER_WEBHOOKS_INSTANCE = "fk_automation_trigger_webhooks_instance_id"
_IX_TRIGGER_WEBHOOKS_INSTANCE = "ix_automation_trigger_webhooks_instance_id"

_FK_DELIVERY_WEBHOOKS_INSTANCE = "fk_automation_delivery_webhooks_instance_id"
_IX_DELIVERY_WEBHOOKS_INSTANCE = "ix_automation_delivery_webhooks_instance_id"

_FK_AUDIT_TOOL_CALLS_INSTANCE = "fk_audit_tool_calls_automation_instance_id"
_IX_AUDIT_TOOL_CALLS_INSTANCE = "ix_audit_tool_calls_automation_instance_id"

_RUN_STATUSES = (
    "running",
    "success",
    "error",
    "rbac_denied",
    "policy_blocked",
    "autonomy_denied",
    "clarification",
    "paused_reconsent",
)


def upgrade() -> None:
    conn = op.get_bind()

    # -------------------------------------------------------------------
    # 1. automations: user_id nullable + published.
    # -------------------------------------------------------------------
    op.alter_column(_AUTOMATIONS, "user_id", nullable=True)
    op.add_column(
        _AUTOMATIONS,
        sa.Column("published", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )

    # -------------------------------------------------------------------
    # 2. automation_instances.
    # -------------------------------------------------------------------
    op.create_table(
        _INSTANCES,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "blueprint_id",
            UUID(as_uuid=True),
            sa.ForeignKey(f"{_AUTOMATIONS}.id", ondelete="RESTRICT", name=_FK_INSTANCES_BLUEPRINT),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey(f"{_USERS}.id", ondelete="CASCADE", name=_FK_INSTANCES_USER),
            nullable=False,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("status", sa.Text(), nullable=False, server_default="active"),
        sa.Column("last_run_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "conversation_id",
            UUID(as_uuid=True),
            sa.ForeignKey(
                f"{_CONVERSATIONS}.id", ondelete="SET NULL", name=_FK_INSTANCES_CONVERSATION
            ),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "status IN ('active', 'paused_reconsent', 'error', 'disabled')",
            name=_CK_INSTANCES_STATUS,
        ),
        sa.UniqueConstraint("blueprint_id", "user_id", name=_UQ_INSTANCES_BLUEPRINT_USER),
    )
    op.create_index(_IX_INSTANCES_USER, _INSTANCES, ["user_id"])

    # -------------------------------------------------------------------
    # 3. automation_instance_steps.
    # -------------------------------------------------------------------
    op.create_table(
        _INSTANCE_STEPS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "instance_id",
            UUID(as_uuid=True),
            sa.ForeignKey(f"{_INSTANCES}.id", ondelete="CASCADE", name=_FK_INSTANCE_STEPS_INSTANCE),
            nullable=False,
        ),
        sa.Column(
            "step_id",
            UUID(as_uuid=True),
            sa.ForeignKey(f"{_STEPS}.id", ondelete="CASCADE", name=_FK_INSTANCE_STEPS_STEP),
            nullable=False,
        ),
        sa.Column("params", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("next_run_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "delivery_conversation_id",
            UUID(as_uuid=True),
            sa.ForeignKey(
                f"{_CONVERSATIONS}.id",
                ondelete="SET NULL",
                name=_FK_INSTANCE_STEPS_DELIVERY_CONV,
            ),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("instance_id", "step_id", name=_UQ_INSTANCE_STEPS_INSTANCE_STEP),
    )
    op.create_index(_IX_INSTANCE_STEPS_NEXT_RUN_AT, _INSTANCE_STEPS, ["next_run_at"])

    # -------------------------------------------------------------------
    # 4. automation_runs + automation_run_deliveries.
    # -------------------------------------------------------------------
    op.create_table(
        _RUNS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "instance_id",
            UUID(as_uuid=True),
            sa.ForeignKey(f"{_INSTANCES}.id", ondelete="CASCADE", name=_FK_RUNS_INSTANCE),
            nullable=False,
        ),
        sa.Column("trigger", sa.Text(), nullable=False),
        sa.Column(
            "started_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("finished_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("token_usage", JSONB, nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "trigger IN ('scheduled', 'manual', 'webhook')",
            name=_CK_RUNS_TRIGGER,
        ),
        sa.CheckConstraint(
            "status IN (" + ", ".join(f"'{v}'" for v in _RUN_STATUSES) + ")",
            name=_CK_RUNS_STATUS,
        ),
    )
    op.create_index(
        _IX_RUNS_INSTANCE_STARTED,
        _RUNS,
        ["instance_id", sa.text("started_at DESC")],
    )

    op.create_table(
        _RUN_DELIVERIES,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "run_id",
            UUID(as_uuid=True),
            sa.ForeignKey(f"{_RUNS}.id", ondelete="CASCADE", name=_FK_RUN_DELIVERIES_RUN),
            nullable=False,
        ),
        sa.Column(
            "step_id",
            UUID(as_uuid=True),
            sa.ForeignKey(f"{_STEPS}.id", ondelete="CASCADE", name=_FK_RUN_DELIVERIES_STEP),
            nullable=False,
        ),
        sa.Column(
            "conversation_id",
            UUID(as_uuid=True),
            sa.ForeignKey(
                f"{_CONVERSATIONS}.id",
                ondelete="CASCADE",
                name=_FK_RUN_DELIVERIES_CONVERSATION,
            ),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("run_id", "step_id", "conversation_id", name=_UQ_RUN_DELIVERIES),
    )

    # -------------------------------------------------------------------
    # 5. persona_automations.
    # -------------------------------------------------------------------
    op.create_table(
        _PERSONA_AUTOMATIONS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "persona_id",
            UUID(as_uuid=True),
            sa.ForeignKey(
                f"{_PERSONAS}.id", ondelete="CASCADE", name=_FK_PERSONA_AUTOMATIONS_PERSONA
            ),
            nullable=False,
        ),
        sa.Column(
            "automation_id",
            UUID(as_uuid=True),
            sa.ForeignKey(
                f"{_AUTOMATIONS}.id",
                ondelete="CASCADE",
                name=_FK_PERSONA_AUTOMATIONS_AUTOMATION,
            ),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("persona_id", "automation_id", name=_UQ_PERSONA_AUTOMATIONS),
    )

    # -------------------------------------------------------------------
    # 6. Additive instance_id columns on the webhook sidecars + audit.
    # -------------------------------------------------------------------
    op.add_column(
        _TRIGGER_WEBHOOKS,
        sa.Column("instance_id", UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        _FK_TRIGGER_WEBHOOKS_INSTANCE,
        _TRIGGER_WEBHOOKS,
        _INSTANCES,
        ["instance_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(_IX_TRIGGER_WEBHOOKS_INSTANCE, _TRIGGER_WEBHOOKS, ["instance_id"])

    op.add_column(
        _DELIVERY_WEBHOOKS,
        sa.Column("instance_id", UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        _FK_DELIVERY_WEBHOOKS_INSTANCE,
        _DELIVERY_WEBHOOKS,
        _INSTANCES,
        ["instance_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(_IX_DELIVERY_WEBHOOKS_INSTANCE, _DELIVERY_WEBHOOKS, ["instance_id"])

    op.add_column(
        _AUDIT_TOOL_CALLS,
        sa.Column("automation_instance_id", UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        _FK_AUDIT_TOOL_CALLS_INSTANCE,
        _AUDIT_TOOL_CALLS,
        _INSTANCES,
        ["automation_instance_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(_IX_AUDIT_TOOL_CALLS_INSTANCE, _AUDIT_TOOL_CALLS, ["automation_instance_id"])

    # -------------------------------------------------------------------
    # 7. Backfill.
    # -------------------------------------------------------------------
    instances_created, instance_steps_created, sidecars_updated, audit_rows_updated = _backfill(
        conn
    )
    logger.warning(
        "0090 backfill: created %s automation_instances row(s), %s "
        "automation_instance_steps row(s); set instance_id on %s webhook "
        "sidecar row(s) and automation_instance_id on %s audit_tool_calls row(s).",
        instances_created,
        instance_steps_created,
        sidecars_updated,
        audit_rows_updated,
    )


def _backfill(conn: sa.engine.Connection) -> tuple[int, int, int, int]:
    """Idempotent backfill, exposed as a standalone function (mirrors
    migrations 0081/0085's precedent) so tests can invoke it directly and
    verify idempotency without going through alembic's revision bookkeeping.

    Returns (instances_created, instance_steps_created, sidecars_updated,
    audit_rows_updated).
    """
    instances_result = conn.execute(
        sa.text(
            f"""
            INSERT INTO {_INSTANCES}
                (id, blueprint_id, user_id, enabled, status, last_run_at,
                 last_error, conversation_id, created_at, updated_at)
            SELECT
                gen_random_uuid(),
                a.id,
                a.user_id,
                a.enabled,
                a.status,
                a.last_run_at,
                a.last_error,
                a.conversation_id,
                now(),
                now()
            FROM {_AUTOMATIONS} a
            WHERE a.user_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM {_INSTANCES} i WHERE i.blueprint_id = a.id
              )
            RETURNING id
            """
        )
    )
    instances_created = instances_result.rowcount

    instance_steps_result = conn.execute(
        sa.text(
            f"""
            INSERT INTO {_INSTANCE_STEPS}
                (id, instance_id, step_id, params, next_run_at,
                 delivery_conversation_id, created_at, updated_at)
            SELECT
                gen_random_uuid(),
                i.id,
                s.id,
                s.params,
                s.next_run_at,
                s.delivery_conversation_id,
                now(),
                now()
            FROM {_STEPS} s
            JOIN {_INSTANCES} i ON i.blueprint_id = s.automation_id
            WHERE NOT EXISTS (
                SELECT 1 FROM {_INSTANCE_STEPS} ist
                WHERE ist.instance_id = i.id AND ist.step_id = s.id
            )
            RETURNING id
            """
        )
    )
    instance_steps_created = instance_steps_result.rowcount

    trigger_sidecars_result = conn.execute(
        sa.text(
            f"""
            UPDATE {_TRIGGER_WEBHOOKS} w
            SET instance_id = i.id
            FROM {_INSTANCES} i
            WHERE i.blueprint_id = w.automation_id
              AND (w.instance_id IS NULL OR w.instance_id <> i.id)
              AND (
                  SELECT COUNT(*) FROM {_INSTANCES} i2 WHERE i2.blueprint_id = w.automation_id
              ) = 1
            """
        )
    )
    delivery_sidecars_result = conn.execute(
        sa.text(
            f"""
            UPDATE {_DELIVERY_WEBHOOKS} w
            SET instance_id = i.id
            FROM {_INSTANCES} i
            WHERE i.blueprint_id = w.automation_id
              AND (w.instance_id IS NULL OR w.instance_id <> i.id)
              AND (
                  SELECT COUNT(*) FROM {_INSTANCES} i2 WHERE i2.blueprint_id = w.automation_id
              ) = 1
            """
        )
    )
    sidecars_updated = (trigger_sidecars_result.rowcount or 0) + (
        delivery_sidecars_result.rowcount or 0
    )

    audit_result = conn.execute(
        sa.text(
            f"""
            UPDATE {_AUDIT_TOOL_CALLS} ac
            SET automation_instance_id = i.id
            FROM {_INSTANCES} i
            WHERE ac.automation_id = i.blueprint_id
              AND (ac.automation_instance_id IS NULL OR ac.automation_instance_id <> i.id)
              AND (
                  SELECT COUNT(*) FROM {_INSTANCES} i2 WHERE i2.blueprint_id = i.blueprint_id
              ) = 1
            """
        )
    )
    audit_rows_updated = audit_result.rowcount or 0

    return instances_created, instance_steps_created, sidecars_updated, audit_rows_updated


def downgrade() -> None:
    conn = op.get_bind()

    # -------------------------------------------------------------------
    # 6 (reverse). Drop the additive instance_id columns.
    # -------------------------------------------------------------------
    op.drop_index(_IX_AUDIT_TOOL_CALLS_INSTANCE, table_name=_AUDIT_TOOL_CALLS)
    op.drop_constraint(_FK_AUDIT_TOOL_CALLS_INSTANCE, _AUDIT_TOOL_CALLS, type_="foreignkey")
    op.drop_column(_AUDIT_TOOL_CALLS, "automation_instance_id")

    op.drop_index(_IX_DELIVERY_WEBHOOKS_INSTANCE, table_name=_DELIVERY_WEBHOOKS)
    op.drop_constraint(_FK_DELIVERY_WEBHOOKS_INSTANCE, _DELIVERY_WEBHOOKS, type_="foreignkey")
    op.drop_column(_DELIVERY_WEBHOOKS, "instance_id")

    op.drop_index(_IX_TRIGGER_WEBHOOKS_INSTANCE, table_name=_TRIGGER_WEBHOOKS)
    op.drop_constraint(_FK_TRIGGER_WEBHOOKS_INSTANCE, _TRIGGER_WEBHOOKS, type_="foreignkey")
    op.drop_column(_TRIGGER_WEBHOOKS, "instance_id")

    # -------------------------------------------------------------------
    # 5 (reverse). persona_automations.
    # -------------------------------------------------------------------
    op.drop_table(_PERSONA_AUTOMATIONS)

    # -------------------------------------------------------------------
    # 4 (reverse). automation_run_deliveries + automation_runs.
    # -------------------------------------------------------------------
    op.drop_table(_RUN_DELIVERIES)
    op.drop_index(_IX_RUNS_INSTANCE_STARTED, table_name=_RUNS)
    op.drop_table(_RUNS)

    # -------------------------------------------------------------------
    # 3 (reverse). automation_instance_steps.
    # -------------------------------------------------------------------
    op.drop_index(_IX_INSTANCE_STEPS_NEXT_RUN_AT, table_name=_INSTANCE_STEPS)
    op.drop_table(_INSTANCE_STEPS)

    # -------------------------------------------------------------------
    # 2 (reverse). automation_instances.
    # -------------------------------------------------------------------
    op.drop_index(_IX_INSTANCES_USER, table_name=_INSTANCES)
    op.drop_table(_INSTANCES)

    # -------------------------------------------------------------------
    # 1 (reverse). automations: drop published, restore user_id NOT NULL.
    # -------------------------------------------------------------------
    op.drop_column(_AUTOMATIONS, "published")

    offenders = conn.execute(
        sa.text(f"SELECT id, display_name FROM {_AUTOMATIONS} WHERE user_id IS NULL")
    ).fetchall()
    if offenders:
        detail = ", ".join(f"{row.id} ({row.display_name!r})" for row in offenders)
        raise RuntimeError(
            "0090 downgrade: found automations row(s) with user_id IS NULL — cannot "
            f"reconstruct the historical NOT NULL constraint: {detail}"
        )
    op.alter_column(_AUTOMATIONS, "user_id", nullable=False)
