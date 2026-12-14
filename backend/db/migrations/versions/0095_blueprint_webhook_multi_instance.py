"""Relax the webhook sidecars' UNIQUE(step_id) to UNIQUE(instance_id,
step_id) — a shared blueprint's second enabler now gets their own webhook
credential instead of a 409. Also extends
``ck_audit_admin_actions_action_type`` with the admin-blueprint-authoring
and persona-automation-attachment action types this change's service layer
emits.

Revision ID: 0095
Revises: 0094
Create Date: 2026-09-04

Part 1 — webhook sidecar re-key
--------------------------------
the ``enable_blueprint`` (``backend/services/automation_blueprints.py``)
already stamps ``instance_id`` on every ``automation_trigger_webhooks``/
``automation_delivery_webhooks`` row it mints — but ``step_id`` on both
tables has stayed globally UNIQUE since migration 0076,
which pre-dates the blueprint/instance split and was never
revisited for it. That leftover column-level UNIQUE(step_id) meant a
SECOND user enabling a webhook-triggered/delivering SHARED blueprint (a
blueprint two users can now both enable) collided on the first
enabler's already-minted row and got a clean 409 (``enable_blueprint``'s
own ``except IntegrityError`` translation) instead of a working credential
of their own — a known, documented limitation (see
``AutomationTriggerWebhook``/``AutomationDeliveryWebhook``'s own
docstrings and ARCHITECTURE.md's remaining-work paragraph).

This migration drops ``uq_automation_trigger_webhooks_step_id`` /
``uq_automation_delivery_webhooks_step_id`` and replaces each with a
composite ``UNIQUE(instance_id, step_id)`` — "one credential per (instance,
step)" is the real invariant: a SINGLE instance still cannot mint two
credentials for the same step (unchanged — nothing does this today), but
two DIFFERENT instances of the same shared blueprint now can, each keyed to
their own row. ``webhook_id`` (the inbound table's opaque, unguessable URL
locator) stays globally UNIQUE — untouched by this migration — since it is
minted fresh per credential regardless of which table's row it belongs to
and must never collide across ANY two rows, shared blueprint or not.

Safety guard before relaxing anything
--------------------------------------
The composite key is only meaningful once every row that has a `step_id`
also carries a real `instance_id` — a legacy row (`step_id` set,
`instance_id` still NULL) would, under `(instance_id, step_id)`, register
as `(NULL, <step_id>)`, and Postgres's standard UNIQUE semantics treat NULL
as distinct from every other value (including another NULL) — so two such
legacy rows sharing a `step_id` would NOT collide, silently reintroducing
the exact ambiguity the legacy step-only fallback tier in
``backend/services/_automations_engine.py``/``backend/automations/runner.py``
existed to resolve safely. Migration 0090's own backfill (and every
``mint_trigger_webhook``/``mint_delivery_webhook`` call since then) always
stamps `instance_id` for a row that also carries `step_id`, so this should
never fire — ``upgrade()`` checks it anyway, on BOTH tables, and RAISES,
naming the offending row's id, rather than silently making the ambiguity
worse. Passing this guard is also what licenses the code-side change this
migration ships alongside (same commit): ``get_delivery_webhook_by_step``
(the legacy step-only fallback tier, tier 2 of what
``runner.py::_deliver_webhook``'s docstring called a "three-tier
resolution") is DELETED, not merely superseded — with `step_id` no longer
globally unique, that tier's `scalar_one_or_none()` could raise
``MultipleResultsFound`` the moment two instances of a shared blueprint
both hold a delivery-webhook row for the "same" step_id, which is now a
normal, expected shape rather than a bug. The remaining two tiers —
``get_delivery_webhook_by_instance_step`` (the (instance, step)-keyed
primary, unaffected by this migration: it always filtered on both columns)
and ``get_delivery_webhook_legacy`` (the pre-migration-0076
``automation_id``-scoped fallback, restricted to `step_id IS NULL` rows,
also unaffected — it was never keyed on `step_id` at all) are unchanged.

Downgrade
---------
Restores the per-column ``UNIQUE(step_id)`` on both tables — but ONLY when
no `(step_id)` value would collide under it, i.e. no `step_id` is shared by
two-or-more rows (which is now possible, and expected, for a shared
blueprint's second-and-later enabler once this migration has shipped and
the admin-authoring surface has published a blueprint at least one
webhook-triggered/delivering block that more than one user has enabled).
Checked on BOTH tables; RAISES, naming the offending duplicated `step_id`
and how many rows share it, rather than attempting a
``CREATE UNIQUE INDEX`` that would fail with an opaque
``DuplicateTableError``/``IntegrityError`` mid-downgrade. Manual
intervention (deciding which of the colliding rows' credentials survives)
is required before downgrading past this migration in that case — the same
"schema round-trips, data may not" posture as migrations 0083/0084/0085/
0090/0094.

Part 2 — admin_actions CHECK extension
----------------------------------------
Mirrors migration 0086's pattern (the last CHECK-extending migration for
this constraint before 0087) exactly. Adds the seven action types this
migration's service layer (``backend/services/automation_blueprints_admin.py``,
``backend/services/personas.py``) emits via ``write_admin_action``:
  blueprint_created
  blueprint_updated
  blueprint_deleted
  blueprint_published
  blueprint_unpublished
  persona_automation_attached
  persona_automation_detached
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0095"
down_revision = "0094"
branch_labels = None
depends_on = None

_TRIGGER_WEBHOOKS = "automation_trigger_webhooks"
_DELIVERY_WEBHOOKS = "automation_delivery_webhooks"

_UQ_TRIGGER_STEP_ID = "uq_automation_trigger_webhooks_step_id"
_UQ_DELIVERY_STEP_ID = "uq_automation_delivery_webhooks_step_id"
_UQ_TRIGGER_INSTANCE_STEP = "uq_automation_trigger_webhooks_instance_step"
_UQ_DELIVERY_INSTANCE_STEP = "uq_automation_delivery_webhooks_instance_step"

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"

# Full set as of migration 0087 (the last migration to touch this CHECK).
_ACTION_VALUES_OLD = (
    "skill_drafted",
    "skill_confirmed",
    "rbac_suggested",
    "rbac_confirmed",
    "mcp_discovered",
    "config_fix_applied",
    "agent_draft",
    "provider_deleted",
    "model_created",
    "model_updated",
    "model_deleted",
    "wrapper_created",
    "wrapper_updated",
    "wrapper_deleted",
    "wrapper_discovery_drafted",
    "wrapper_operation_tested",
    "role_created",
    "role_updated",
    "role_deleted",
    "local_server_created",
    "local_server_updated",
    "local_server_deleted",
    "local_server_tools_promoted",
    "chat_policy_updated",
    "automation_block_created",
    "automation_block_updated",
    "automation_block_deleted",
    "persona_created",
    "persona_updated",
    "persona_deleted",
    "persona_skill_attached",
    "persona_skill_detached",
    "persona_granted",
    "persona_revoked",
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + (
    "blueprint_created",
    "blueprint_updated",
    "blueprint_deleted",
    "blueprint_published",
    "blueprint_unpublished",
    "persona_automation_attached",
    "persona_automation_detached",
)


def _check_expr(values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"action_type IN ({quoted})"


def _assert_no_null_instance_with_step(conn: sa.engine.Connection, table: str) -> None:
    row = conn.execute(
        sa.text(f"SELECT id FROM {table} WHERE step_id IS NOT NULL AND instance_id IS NULL LIMIT 1")
    ).first()
    if row is not None:
        raise RuntimeError(
            f"Migration 0095: {table} row {row.id} has step_id set but instance_id "
            "still NULL — a legacy row that never got backfilled/stamped. Relaxing "
            "step_id's UNIQUE to (instance_id, step_id) is only safe once every "
            "step-keyed row also carries a real instance_id (two such NULL-instance "
            "rows sharing a step_id would not collide under the new key, silently "
            "reintroducing the ambiguity the old step-only fallback existed to "
            "resolve). Backfill instance_id for this row before re-running this "
            "migration."
        )


def _assert_no_duplicate_step_id(conn: sa.engine.Connection, table: str) -> None:
    row = conn.execute(
        sa.text(
            f"""
            SELECT step_id, COUNT(*) AS n
            FROM {table}
            WHERE step_id IS NOT NULL
            GROUP BY step_id
            HAVING COUNT(*) > 1
            LIMIT 1
            """
        )
    ).first()
    if row is not None:
        raise RuntimeError(
            f"Cannot downgrade migration 0095: {table} has {row.n} rows sharing "
            f"step_id {row.step_id} — restoring the per-column UNIQUE(step_id) would "
            "violate it. This happens once a shared blueprint's webhook-triggered/"
            "delivering block has been enabled by more than one user (each enabler "
            "now correctly holds their own row for the 'same' step_id — the whole "
            "point of this migration). Manual intervention (deciding which "
            "enabler's credential survives) is required before downgrading past "
            "this migration."
        )


def upgrade() -> None:
    conn = op.get_bind()
    _assert_no_null_instance_with_step(conn, _TRIGGER_WEBHOOKS)
    _assert_no_null_instance_with_step(conn, _DELIVERY_WEBHOOKS)

    op.drop_constraint(_UQ_TRIGGER_STEP_ID, _TRIGGER_WEBHOOKS, type_="unique")
    op.create_unique_constraint(
        _UQ_TRIGGER_INSTANCE_STEP, _TRIGGER_WEBHOOKS, ["instance_id", "step_id"]
    )

    op.drop_constraint(_UQ_DELIVERY_STEP_ID, _DELIVERY_WEBHOOKS, type_="unique")
    op.create_unique_constraint(
        _UQ_DELIVERY_INSTANCE_STEP, _DELIVERY_WEBHOOKS, ["instance_id", "step_id"]
    )

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _check_expr(_ACTION_VALUES_NEW),
    )


def downgrade() -> None:
    conn = op.get_bind()
    _assert_no_duplicate_step_id(conn, _TRIGGER_WEBHOOKS)
    _assert_no_duplicate_step_id(conn, _DELIVERY_WEBHOOKS)

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _check_expr(_ACTION_VALUES_OLD),
    )

    op.drop_constraint(_UQ_DELIVERY_INSTANCE_STEP, _DELIVERY_WEBHOOKS, type_="unique")
    op.create_unique_constraint(_UQ_DELIVERY_STEP_ID, _DELIVERY_WEBHOOKS, ["step_id"])

    op.drop_constraint(_UQ_TRIGGER_INSTANCE_STEP, _TRIGGER_WEBHOOKS, type_="unique")
    op.create_unique_constraint(_UQ_TRIGGER_STEP_ID, _TRIGGER_WEBHOOKS, ["step_id"])
