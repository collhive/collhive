"""Migration contract tests, part 5 of 8 (split from test_migrations.py)."""

import uuid

import pytest
import sqlalchemy
from alembic import command

from backend.tests.fixtures.migration_contracts import (
    _insert_automation_block_full,
    _insert_automation_instance,
    _insert_automation_instance_full,
    _insert_automation_instance_step,
    _insert_automation_row,
    _insert_automation_run,
    _insert_automation_run_delivery,
    _insert_automation_run_full,
    _insert_automation_step_full,
    _insert_blueprint,
    _insert_conversation,
    _insert_message_full,
    _insert_persona,
    _insert_persona_automation,
    _insert_provider_and_model,
    _insert_role_and_user,
    _insert_skill_group,
)


def test_automation_run_deliveries_unique_run_step_conversation(db_engine):
    """UNIQUE(run_id, step_id, conversation_id) rejects recording the exact
    same delivery twice."""
    with db_engine.begin() as conn:
        user_id = _insert_role_and_user(conn)
        blueprint_id = _insert_blueprint(conn, user_id=user_id)
        block_id = uuid.uuid4()
        _insert_automation_block_full(conn, block_id, kind="delivery", subtype="chat")
        step_id = _insert_automation_step_full(
            conn, blueprint_id, block_id, role="delivery", position=0
        )
        instance_id = _insert_automation_instance(conn, blueprint_id=blueprint_id, user_id=user_id)
        run_id = _insert_automation_run(conn, instance_id=instance_id, status="success")
        conversation_id = _insert_conversation(conn, user_id=user_id)
        _insert_automation_run_delivery(
            conn, run_id=run_id, step_id=step_id, conversation_id=conversation_id
        )

    with pytest.raises(sqlalchemy.exc.IntegrityError):
        with db_engine.begin() as conn:
            _insert_automation_run_delivery(
                conn, run_id=run_id, step_id=step_id, conversation_id=conversation_id
            )


def test_persona_automations_unique_rejects_duplicate_but_allows_second_persona(db_engine):
    """The many-to-many capability the table exists for: an automation CAN
    attach to a second, different persona — but attaching the SAME automation
    to the SAME persona twice is rejected (mirrors persona_skills exactly)."""
    with db_engine.begin() as conn:
        user_id = _insert_role_and_user(conn)
        model_id = _insert_provider_and_model(conn)
        group_a = _insert_skill_group(conn, model_id)
        group_b = _insert_skill_group(conn, model_id)
        persona_a = _insert_persona(conn, skill_group_id=group_a, name="Finance")
        persona_b = _insert_persona(conn, skill_group_id=group_b, name="Ops")
        blueprint_id = _insert_blueprint(conn, user_id=user_id)
        _insert_persona_automation(conn, persona_id=persona_a, automation_id=blueprint_id)

    with db_engine.begin() as conn:
        _insert_persona_automation(conn, persona_id=persona_b, automation_id=blueprint_id)
        count = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM persona_automations WHERE automation_id = :a"),
            {"a": str(blueprint_id)},
        ).scalar_one()
    assert count == 2, "the blueprint must now be attached to two personas"

    with pytest.raises(sqlalchemy.exc.IntegrityError):
        with db_engine.begin() as conn:
            _insert_persona_automation(conn, persona_id=persona_a, automation_id=blueprint_id)


def test_automation_instances_blueprint_id_restrict_blocks_blueprint_delete(db_engine):
    """RESTRICT — a blueprint with a live instance cannot be deleted (mirrors
    automation_steps.block_id's own RESTRICT precedent). An ADMIN blueprint
    here: since migration 0141 deleting an employee-own automation first
    removes the owner's own instance of it (the persona/user delete cascades
    rely on that), so the RESTRICT shows on the shared kind — and, for an
    own automation, on any OTHER user's instance."""
    with db_engine.begin() as conn:
        user_id = _insert_role_and_user(conn)
        blueprint_id = _insert_blueprint(conn, user_id=None)
        _insert_automation_instance(conn, blueprint_id=blueprint_id, user_id=user_id)

    with pytest.raises(sqlalchemy.exc.IntegrityError):
        with db_engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM automations WHERE id = :id"),
                {"id": str(blueprint_id)},
            )


def test_automation_instance_steps_cascade_delete_on_instance(db_engine):
    with db_engine.begin() as conn:
        user_id = _insert_role_and_user(conn)
        blueprint_id = _insert_blueprint(conn, user_id=user_id)
        block_id = uuid.uuid4()
        _insert_automation_block_full(conn, block_id, kind="trigger", subtype="scheduled")
        step_id = _insert_automation_step_full(
            conn, blueprint_id, block_id, role="trigger", position=0
        )
        instance_id = _insert_automation_instance(conn, blueprint_id=blueprint_id, user_id=user_id)
        _insert_automation_instance_step(conn, instance_id=instance_id, step_id=step_id)

    with db_engine.begin() as conn:
        conn.execute(
            sqlalchemy.text("DELETE FROM automation_instances WHERE id = :id"),
            {"id": str(instance_id)},
        )
        count = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM automation_instance_steps")
        ).scalar_one()
    assert count == 0


def test_automation_runs_cascade_delete_on_instance(db_engine):
    with db_engine.begin() as conn:
        user_id = _insert_role_and_user(conn)
        blueprint_id = _insert_blueprint(conn, user_id=user_id)
        instance_id = _insert_automation_instance(conn, blueprint_id=blueprint_id, user_id=user_id)
        _insert_automation_run(conn, instance_id=instance_id)

    with db_engine.begin() as conn:
        conn.execute(
            sqlalchemy.text("DELETE FROM automation_instances WHERE id = :id"),
            {"id": str(instance_id)},
        )
        count = conn.execute(sqlalchemy.text("SELECT COUNT(*) FROM automation_runs")).scalar_one()
    assert count == 0


def test_automation_run_deliveries_cascade_delete_on_run(db_engine):
    with db_engine.begin() as conn:
        user_id = _insert_role_and_user(conn)
        blueprint_id = _insert_blueprint(conn, user_id=user_id)
        block_id = uuid.uuid4()
        _insert_automation_block_full(conn, block_id, kind="delivery", subtype="chat")
        step_id = _insert_automation_step_full(
            conn, blueprint_id, block_id, role="delivery", position=0
        )
        instance_id = _insert_automation_instance(conn, blueprint_id=blueprint_id, user_id=user_id)
        run_id = _insert_automation_run(conn, instance_id=instance_id, status="success")
        conversation_id = _insert_conversation(conn, user_id=user_id)
        _insert_automation_run_delivery(
            conn, run_id=run_id, step_id=step_id, conversation_id=conversation_id
        )

    with db_engine.begin() as conn:
        conn.execute(
            sqlalchemy.text("DELETE FROM automation_runs WHERE id = :id"), {"id": str(run_id)}
        )
        count = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM automation_run_deliveries")
        ).scalar_one()
    assert count == 0


def test_persona_automations_cascade_delete_on_persona(db_engine):
    with db_engine.begin() as conn:
        user_id = _insert_role_and_user(conn)
        model_id = _insert_provider_and_model(conn)
        group_id = _insert_skill_group(conn, model_id)
        persona_id = _insert_persona(conn, skill_group_id=group_id)
        blueprint_id = _insert_blueprint(conn, user_id=user_id)
        _insert_persona_automation(conn, persona_id=persona_id, automation_id=blueprint_id)

    with db_engine.begin() as conn:
        conn.execute(
            sqlalchemy.text("DELETE FROM personas WHERE id = :id"), {"id": str(persona_id)}
        )
        count = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM persona_automations")
        ).scalar_one()
    assert count == 0


def test_persona_automations_cascade_delete_on_automation(db_engine):
    """Deleting the BLUEPRINT (with no instance to trip the RESTRICT FK)
    cascade-deletes its persona_automations attachment rows."""
    with db_engine.begin() as conn:
        user_id = _insert_role_and_user(conn)
        model_id = _insert_provider_and_model(conn)
        group_id = _insert_skill_group(conn, model_id)
        persona_id = _insert_persona(conn, skill_group_id=group_id)
        blueprint_id = _insert_blueprint(conn, user_id=user_id)
        _insert_persona_automation(conn, persona_id=persona_id, automation_id=blueprint_id)

    with db_engine.begin() as conn:
        conn.execute(
            sqlalchemy.text("DELETE FROM automations WHERE id = :id"), {"id": str(blueprint_id)}
        )
        count = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM persona_automations")
        ).scalar_one()
    assert count == 0


def test_0090_backfill_creates_one_instance_per_automation_with_copied_state(migrated_db):
    """Every pre-existing automations row (0089 schema) gets exactly one
    automation_instances row: blueprint_id = the automation's own id,
    user_id/enabled/status/last_run_at/last_error/conversation_id all copied
    verbatim."""
    from alembic import command

    db = migrated_db("0089")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            automation_id = uuid.uuid4()
            conversation_id = _insert_conversation(conn, user_id=user_id)
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automations "
                    "(id, user_id, display_name, enabled, status, last_run_at, "
                    "last_error, conversation_id) "
                    "VALUES (:id, :u, 'Digest', false, 'error', now(), "
                    "'boom', :conv)"
                ),
                {"id": str(automation_id), "u": str(user_id), "conv": str(conversation_id)},
            )

        command.upgrade(db.cfg, "0090")

        with engine.begin() as conn:
            row = conn.execute(
                sqlalchemy.text(
                    "SELECT blueprint_id, user_id, enabled, status, last_run_at, "
                    "last_error, conversation_id FROM automation_instances "
                    "WHERE blueprint_id = :b"
                ),
                {"b": str(automation_id)},
            ).one()
            count = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_instances")
            ).scalar_one()

        assert row.blueprint_id == automation_id
        assert row.user_id == user_id
        assert row.enabled is False
        assert row.status == "error"
        assert row.last_run_at is not None
        assert row.last_error == "boom"
        assert row.conversation_id == conversation_id
        assert count == 1, "exactly one instance per pre-existing automation"
    finally:
        engine.dispose()


def test_0090_backfill_creates_one_instance_step_per_step_with_copied_values(migrated_db):
    """Every pre-existing automation_steps row gets exactly one
    automation_instance_steps row, joined to the instance backfilled from
    that step's automation: params/next_run_at/delivery_conversation_id all
    copied verbatim (and NOT cleared on automation_steps itself)."""
    from alembic import command

    db = migrated_db("0089")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            automation_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automations (id, user_id, display_name) VALUES (:id, :u, 'Digest')"
                ),
                {"id": str(automation_id), "u": str(user_id)},
            )
            trigger_block_id = uuid.uuid4()
            _insert_automation_block_full(
                conn, trigger_block_id, kind="trigger", subtype="scheduled"
            )
            trigger_step_id = _insert_automation_step_full(
                conn, automation_id, trigger_block_id, role="trigger", position=0
            )
            conn.execute(
                sqlalchemy.text(
                    'UPDATE automation_steps SET params = \'{"focus": "sales"}\'::jsonb, '
                    "next_run_at = now() WHERE id = :id"
                ),
                {"id": str(trigger_step_id)},
            )

            delivery_block_id = uuid.uuid4()
            _insert_automation_block_full(conn, delivery_block_id, kind="delivery", subtype="chat")
            delivery_step_id = _insert_automation_step_full(
                conn, automation_id, delivery_block_id, role="delivery", position=0
            )
            delivery_conversation_id = _insert_conversation(conn, user_id=user_id)
            conn.execute(
                sqlalchemy.text(
                    "UPDATE automation_steps SET delivery_conversation_id = :c WHERE id = :id"
                ),
                {"c": str(delivery_conversation_id), "id": str(delivery_step_id)},
            )

        command.upgrade(db.cfg, "0090")

        with engine.begin() as conn:
            trigger_row = conn.execute(
                sqlalchemy.text(
                    "SELECT params, next_run_at, delivery_conversation_id "
                    "FROM automation_instance_steps WHERE step_id = :id"
                ),
                {"id": str(trigger_step_id)},
            ).one()
            delivery_row = conn.execute(
                sqlalchemy.text(
                    "SELECT params, next_run_at, delivery_conversation_id "
                    "FROM automation_instance_steps WHERE step_id = :id"
                ),
                {"id": str(delivery_step_id)},
            ).one()
            count = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_instance_steps")
            ).scalar_one()

            # The step-level (blueprint default) values must survive
            # unchanged — the migration copies, it does not clear.
            step_row = conn.execute(
                sqlalchemy.text("SELECT params, next_run_at FROM automation_steps WHERE id = :id"),
                {"id": str(trigger_step_id)},
            ).one()

        assert trigger_row.params == {"focus": "sales"}
        assert trigger_row.next_run_at is not None
        assert trigger_row.delivery_conversation_id is None
        assert delivery_row.delivery_conversation_id == delivery_conversation_id
        assert delivery_row.params == {}
        assert count == 2, "exactly one instance_step per pre-existing step"
        assert step_row.params == {"focus": "sales"}, (
            "the blueprint's own automation_steps.params must survive the backfill unchanged"
        )
        assert step_row.next_run_at is not None
    finally:
        engine.dispose()


def test_0090_backfill_sets_instance_id_on_sidecars_and_audit_tool_calls(migrated_db):
    """instance_id is set on both webhook sidecars (keyed by automation_id
    today) and automation_instance_id is set on audit_tool_calls, both from
    the automation_id -> instance.blueprint_id mapping backfilled by this
    migration."""
    from alembic import command

    db = migrated_db("0089")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            automation_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automations (id, user_id, display_name) "
                    "VALUES (:id, :u, 'Webhook automation')"
                ),
                {"id": str(automation_id), "u": str(user_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_trigger_webhooks "
                    "(id, webhook_id, automation_id, secret_hash, auth_type) "
                    "VALUES (gen_random_uuid(), 'wh-0090-1', :a, 'deadbeef', 'token')"
                ),
                {"a": str(automation_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_delivery_webhooks "
                    "(id, automation_id, target_url, auth_type, encrypted_secret) "
                    "VALUES (gen_random_uuid(), :a, 'https://example.com/hook', 'token', "
                    "pgp_sym_encrypt('shh', 'test-dek'))"
                ),
                {"a": str(automation_id)},
            )
            audit_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO audit_tool_calls (id, user_id, user_role, status, automation_id) "
                    "VALUES (:id, :u, 'employee', 'success', :a)"
                ),
                {"id": str(audit_id), "u": str(user_id), "a": str(automation_id)},
            )

        command.upgrade(db.cfg, "0090")

        with engine.begin() as conn:
            instance_id = conn.execute(
                sqlalchemy.text("SELECT id FROM automation_instances WHERE blueprint_id = :b"),
                {"b": str(automation_id)},
            ).scalar_one()
            trigger_instance_id = conn.execute(
                sqlalchemy.text(
                    "SELECT instance_id FROM automation_trigger_webhooks WHERE automation_id = :a"
                ),
                {"a": str(automation_id)},
            ).scalar_one()
            delivery_instance_id = conn.execute(
                sqlalchemy.text(
                    "SELECT instance_id FROM automation_delivery_webhooks WHERE automation_id = :a"
                ),
                {"a": str(automation_id)},
            ).scalar_one()
            audit_instance_id = conn.execute(
                sqlalchemy.text(
                    "SELECT automation_instance_id FROM audit_tool_calls WHERE id = :id"
                ),
                {"id": str(audit_id)},
            ).scalar_one()

        assert trigger_instance_id == instance_id
        assert delivery_instance_id == instance_id
        assert audit_instance_id == instance_id
    finally:
        engine.dispose()


def test_0090_backfill_idempotent_and_skips_existing(migrated_db):
    """Calling the backfill body a second time directly on the same
    connection creates/updates no further rows."""
    import importlib

    from alembic import command

    db = migrated_db("0089")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            automation_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automations (id, user_id, display_name) VALUES (:id, :u, 'Digest')"
                ),
                {"id": str(automation_id), "u": str(user_id)},
            )
            block_id = uuid.uuid4()
            _insert_automation_block_full(conn, block_id, kind="trigger", subtype="scheduled")
            _insert_automation_step_full(conn, automation_id, block_id, role="trigger", position=0)
            audit_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO audit_tool_calls (id, user_id, user_role, status, automation_id) "
                    "VALUES (:id, :u, 'employee', 'success', :a)"
                ),
                {"id": str(audit_id), "u": str(user_id), "a": str(automation_id)},
            )

        command.upgrade(db.cfg, "0090")

        with engine.begin() as conn:
            instances_after_up1 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_instances")
            ).scalar_one()
            steps_after_up1 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_instance_steps")
            ).scalar_one()
        assert instances_after_up1 == 1
        assert steps_after_up1 == 1

        mig = importlib.import_module("backend.db.migrations.versions.0090_blueprint_instances")
        with engine.begin() as conn:
            (
                instances_created,
                instance_steps_created,
                sidecars_updated,
                audit_rows_updated,
            ) = mig._backfill(conn)
            assert instances_created == 0
            assert instance_steps_created == 0
            assert sidecars_updated == 0
            # The audit row's automation_instance_id was already set correctly
            # on the first pass, so the second pass's WHERE clause (which
            # only re-writes a row whose value is NULL or WRONG) matches none.
            assert audit_rows_updated == 0

            instances_after_up2 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_instances")
            ).scalar_one()
            steps_after_up2 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_instance_steps")
            ).scalar_one()
        assert instances_after_up2 == 1
        assert steps_after_up2 == 1
    finally:
        engine.dispose()


def test_0090_backfill_sidecar_and_audit_updates_stable_across_reruns_with_two_instances(
    migrated_db,
):
    """Once a blueprint has MORE THAN ONE
    ``automation_instances`` row (the "N users share a blueprint" shape —
    not producible today, inserted directly here), the bare
    ``i.blueprint_id = w.automation_id`` join in the sidecar/audit UPDATEs
    has no further predicate to pick between them: re-running the backfill
    picks whichever instance the UPDATE...FROM happens to match against
    the current ``<> i.id`` predicate, deterministically flipping the
    sidecar's/audit row's ``instance_id`` away from whatever it was set to
    on a PRIOR run. That is not idempotent — the value written differs
    between runs — so the fix skips these three UPDATEs entirely once a
    blueprint has more than one instance, and this test proves the
    stability across two direct ``_backfill`` calls with two instances
    present."""
    import importlib

    from alembic import command

    db = migrated_db("0089")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            automation_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automations (id, user_id, display_name) "
                    "VALUES (:id, :u, 'Shared-shape webhook automation')"
                ),
                {"id": str(automation_id), "u": str(user_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_trigger_webhooks "
                    "(id, webhook_id, automation_id, secret_hash, auth_type) "
                    "VALUES (gen_random_uuid(), 'wh-0090-f2', :a, 'deadbeef', 'token')"
                ),
                {"a": str(automation_id)},
            )
            audit_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO audit_tool_calls (id, user_id, user_role, status, automation_id) "
                    "VALUES (:id, :u, 'employee', 'success', :a)"
                ),
                {"id": str(audit_id), "u": str(user_id), "a": str(automation_id)},
            )

        # First upgrade: backfills exactly one instance, and points the
        # sidecar/audit row at it.
        command.upgrade(db.cfg, "0090")

        with engine.begin() as conn:
            instance_1_id = conn.execute(
                sqlalchemy.text("SELECT id FROM automation_instances WHERE blueprint_id = :b"),
                {"b": str(automation_id)},
            ).scalar_one()
            trigger_instance_id_1 = conn.execute(
                sqlalchemy.text(
                    "SELECT instance_id FROM automation_trigger_webhooks WHERE automation_id = :a"
                ),
                {"a": str(automation_id)},
            ).scalar_one()
            audit_instance_id_1 = conn.execute(
                sqlalchemy.text(
                    "SELECT automation_instance_id FROM audit_tool_calls WHERE id = :id"
                ),
                {"id": str(audit_id)},
            ).scalar_one()
        assert trigger_instance_id_1 == instance_1_id
        assert audit_instance_id_1 == instance_1_id

        # Now introduce a SECOND instance of the SAME blueprint (a
        # different user) — the shape this migration cannot itself produce
        # today, but that a later slice will.
        with engine.begin() as conn:
            user_b_id = _insert_role_and_user(conn)
            instance_2_id = _insert_automation_instance(
                conn, blueprint_id=automation_id, user_id=user_b_id
            )

        # Re-run the backfill body directly a SECOND time (now with two
        # instances for this blueprint) and a THIRD time for good measure —
        # the sidecar/audit instance_id must stay pinned to instance_1,
        # never flip to instance_2, and no rows should be reported updated.
        mig = importlib.import_module("backend.db.migrations.versions.0090_blueprint_instances")
        for _ in range(2):
            with engine.begin() as conn:
                (
                    instances_created,
                    instance_steps_created,
                    sidecars_updated,
                    audit_rows_updated,
                ) = mig._backfill(conn)
                assert instances_created == 0
                assert instance_steps_created == 0
                assert sidecars_updated == 0, (
                    "the sidecar UPDATE must skip a blueprint with more than one "
                    "instance rather than flip instance_id to an arbitrary one"
                )
                assert audit_rows_updated == 0, (
                    "the audit UPDATE must skip a blueprint with more than one "
                    "instance rather than flip automation_instance_id to an "
                    "arbitrary one"
                )

                trigger_instance_id_after = conn.execute(
                    sqlalchemy.text(
                        "SELECT instance_id FROM automation_trigger_webhooks "
                        "WHERE automation_id = :a"
                    ),
                    {"a": str(automation_id)},
                ).scalar_one()
                audit_instance_id_after = conn.execute(
                    sqlalchemy.text(
                        "SELECT automation_instance_id FROM audit_tool_calls WHERE id = :id"
                    ),
                    {"id": str(audit_id)},
                ).scalar_one()

            assert trigger_instance_id_after == instance_1_id, (
                f"sidecar instance_id flipped away from the original instance "
                f"({instance_1_id}) to {trigger_instance_id_after} across a "
                f"re-run — not idempotent with two instances present"
            )
            assert audit_instance_id_after == instance_1_id, (
                f"audit row's automation_instance_id flipped away from the "
                f"original instance ({instance_1_id}) to "
                f"{audit_instance_id_after} across a re-run — not idempotent "
                f"with two instances present"
            )
        assert instance_2_id != instance_1_id  # sanity: genuinely two distinct instances
    finally:
        engine.dispose()


def test_0090_downgrade_raises_if_automations_user_id_is_null(migrated_db):
    """Fail-loudly guard: if any automations row has user_id IS NULL at
    downgrade time, there is no historically-valid owner to reconstruct the
    NOT NULL constraint with, so downgrade raises rather than fabricating
    one or silently leaving the constraint unenforced."""
    from alembic import command

    db = migrated_db("head")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            _insert_blueprint(conn, user_id=None)

        with pytest.raises(RuntimeError, match="user_id IS NULL"):
            command.downgrade(db.cfg, "0089")
    finally:
        engine.dispose()


def test_0090_migration_up_down_up_clean(migrated_db):
    """Reversibility: downgrade drops every new table/column (and, since
    the migration introduces no reader of them, nothing but their own backfilled
    rows is lost); re-upgrading recreates everything and re-backfills
    identically. automations/automation_steps themselves are unaffected
    beyond the published column and user_id's nullability."""
    from alembic import command

    db = migrated_db("0089")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            automation_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automations (id, user_id, display_name) VALUES (:id, :u, 'Digest')"
                ),
                {"id": str(automation_id), "u": str(user_id)},
            )
            block_id = uuid.uuid4()
            _insert_automation_block_full(conn, block_id, kind="trigger", subtype="scheduled")
            _insert_automation_step_full(conn, automation_id, block_id, role="trigger", position=0)

        # --- up -----------------------------------------------------------
        command.upgrade(db.cfg, "0090")
        inspector = sqlalchemy.inspect(engine)
        for table in (
            "automation_instances",
            "automation_instance_steps",
            "automation_runs",
            "automation_run_deliveries",
            "persona_automations",
        ):
            assert table in inspector.get_table_names()
        with engine.begin() as conn:
            instances_up1 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_instances")
            ).scalar_one()
        assert instances_up1 == 1

        # --- down ---------------------------------------------------------
        command.downgrade(db.cfg, "0089")
        inspector = sqlalchemy.inspect(engine)
        for table in (
            "automation_instances",
            "automation_instance_steps",
            "automation_runs",
            "automation_run_deliveries",
            "persona_automations",
        ):
            assert table not in inspector.get_table_names()
        automation_cols = {c["name"] for c in inspector.get_columns("automations")}
        assert "published" not in automation_cols
        with engine.begin() as conn:
            row = conn.execute(
                sqlalchemy.text("SELECT user_id, display_name FROM automations WHERE id = :id"),
                {"id": str(automation_id)},
            ).one()
        assert row.user_id == user_id, "the blueprint's own data must be completely unaffected"
        assert row.display_name == "Digest"

        # --- up again -------------------------------------------------------
        command.upgrade(db.cfg, "0090")
        with engine.begin() as conn:
            instances_up2 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_instances")
            ).scalar_one()
            steps_up2 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_instance_steps")
            ).scalar_one()
        assert instances_up2 == 1, "re-upgrading must recreate the backfilled instance"
        assert steps_up2 == 1, "re-upgrading must recreate the backfilled instance_step"
    finally:
        engine.dispose()


def test_0092_fk_exists_and_set_null_on_run_delete(migrated_db):
    """The FK itself: messages.automation_run_id -> automation_runs.id, ON
    DELETE SET NULL. Real end-to-end proof, not just an inspector shape
    check: insert a message tagged with a REAL run, delete that run
    directly, and confirm the message survives with its tag cleared."""

    db = migrated_db("head")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        inspector = sqlalchemy.inspect(engine)
        fks = inspector.get_foreign_keys("messages")
        run_fks = [fk for fk in fks if fk["referred_table"] == "automation_runs"]
        assert len(run_fks) == 1, f"expected exactly one FK to automation_runs, got {run_fks}"
        assert run_fks[0]["constrained_columns"] == ["automation_run_id"]
        # SQLAlchemy's reflected "ondelete" is uppercase.
        assert (run_fks[0].get("options") or {}).get("ondelete") == "SET NULL"

        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            conversation_id = _insert_conversation(conn, user_id=user_id)
            automation_id = uuid.uuid4()
            _insert_automation_row(
                conn, automation_id=automation_id, user_id=user_id, display_name="Digest"
            )
            instance_id = _insert_automation_instance_full(
                conn, blueprint_id=automation_id, user_id=user_id
            )
            run_id = _insert_automation_run_full(conn, instance_id=instance_id)
            message_id = _insert_message_full(
                conn, conversation_id=conversation_id, sequence=1, automation_run_id=run_id
            )

        # The run is deleted directly (not via its instance) — the FK's own
        # ON DELETE SET NULL must fire, not some other cascade.
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM automation_runs WHERE id = :id"), {"id": str(run_id)}
            )

        with engine.begin() as conn:
            row = conn.execute(
                sqlalchemy.text("SELECT automation_run_id FROM messages WHERE id = :id"),
                {"id": str(message_id)},
            ).one()
        assert row.automation_run_id is None, (
            "the message must survive its run's deletion with automation_run_id cleared, "
            "not the message itself being deleted"
        )
    finally:
        engine.dispose()


def test_0092_backfill_nulls_orphan_tokens(migrated_db):
    """Any pre-existing automation_run_id token with no matching
    automation_runs row (every one written before the runner existed —
    see the migration's own docstring) must be set NULL by the backfill,
    not left dangling (which would make the FK impossible to add). A token
    that DOES have a matching row (every
    existing case here was an orphan, so nothing pinned the backfill's own
    `NOT EXISTS` guard: a broken/dropped guard that NULLed EVERYTHING would
    have left every one of these assertions green) must survive untouched."""
    from alembic import command

    db = migrated_db("0091")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            conversation_id = _insert_conversation(conn, user_id=user_id)
            orphan_token = uuid.uuid4()
            message_id = _insert_message_full(
                conn, conversation_id=conversation_id, sequence=1, automation_run_id=orphan_token
            )
            # A plain, untagged message must be left alone (still NULL).
            untagged_id = _insert_message_full(
                conn, conversation_id=conversation_id, sequence=2, automation_run_id=None
            )
            # A token that DOES match a real automation_runs row
            # — automation_runs/automation_instances already exist as of
            # migration 0090, well before 0091/0092, so both tables are
            # reachable at this revision.
            automation_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automations (id, user_id, display_name) VALUES (:id, :u, 'Digest')"
                ),
                {"id": str(automation_id), "u": str(user_id)},
            )
            instance_id = _insert_automation_instance_full(
                conn, blueprint_id=automation_id, user_id=user_id
            )
            real_run_id = _insert_automation_run_full(conn, instance_id=instance_id)
            real_message_id = _insert_message_full(
                conn, conversation_id=conversation_id, sequence=3, automation_run_id=real_run_id
            )

        command.upgrade(db.cfg, "0092")

        with engine.begin() as conn:
            row = conn.execute(
                sqlalchemy.text("SELECT automation_run_id FROM messages WHERE id = :id"),
                {"id": str(message_id)},
            ).one()
            untagged_row = conn.execute(
                sqlalchemy.text("SELECT automation_run_id FROM messages WHERE id = :id"),
                {"id": str(untagged_id)},
            ).one()
            real_row = conn.execute(
                sqlalchemy.text("SELECT automation_run_id FROM messages WHERE id = :id"),
                {"id": str(real_message_id)},
            ).one()
        assert row.automation_run_id is None, (
            "an orphan legacy token (no matching automation_runs row) must be NULLed "
            "by the backfill so the FK can be added"
        )
        assert untagged_row.automation_run_id is None
        assert real_row.automation_run_id == real_run_id, (
            "a token that matches a REAL automation_runs row must survive the "
            "backfill untouched — only orphan tokens are NULLed"
        )
    finally:
        engine.dispose()


def test_0092_migration_up_down_up_clean(migrated_db):
    """Reversibility in SHAPE (not data — see the migration's own
    docstring): downgrade drops only the FK constraint; the column and its
    data are untouched. Re-upgrading re-adds the FK cleanly."""
    from alembic import command

    db = migrated_db("0092")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        inspector = sqlalchemy.inspect(engine)
        fks = inspector.get_foreign_keys("messages")
        assert any(fk["referred_table"] == "automation_runs" for fk in fks)

        command.downgrade(db.cfg, "0091")
        inspector = sqlalchemy.inspect(engine)
        fks = inspector.get_foreign_keys("messages")
        assert not any(fk["referred_table"] == "automation_runs" for fk in fks), (
            "downgrade must drop the FK constraint"
        )
        # The column itself survives the downgrade (only the constraint is
        # dropped) — still a real, queryable column.
        cols = {c["name"] for c in inspector.get_columns("messages")}
        assert "automation_run_id" in cols

        command.upgrade(db.cfg, "0092")
        inspector = sqlalchemy.inspect(engine)
        fks = inspector.get_foreign_keys("messages")
        assert any(fk["referred_table"] == "automation_runs" for fk in fks), (
            "re-upgrading must re-add the FK"
        )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0093 — partial index on skills.owner_user_id
# ---------------------------------------------------------------------------


def test_skills_owner_indexes_and_persona_name_index_at_head(db_engine):
    """At HEAD (migration 0139): the persona name index
    ``ix_personas_name_lower_unique`` on ``lower(btrim(name))`` is a plain
    unique index again (no private personas, so no ``WHERE owner_user_id IS
    NULL``), the per-owner name index is gone, and ``skills`` carries two
    PARTIAL indexes on its owner columns. Queried via ``pg_indexes`` — the
    WHERE clause of a partial index isn't reliably surfaced through
    SQLAlchemy's reflection."""
    with db_engine.begin() as conn:
        defs = dict(
            conn.execute(
                sqlalchemy.text(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE tablename IN ('skills', 'personas')"
                )
            ).all()
        )
    shared = defs["ix_personas_name_lower_unique"]
    assert "UNIQUE" in shared and "lower(btrim(name))" in shared
    assert "WHERE" not in shared, shared
    assert "ix_personas_owner_name_lower_unique" not in defs
    by_user = defs["ix_skills_owner_user_id_personal"]
    assert "WHERE (owner_user_id IS NOT NULL)" in by_user, by_user
    by_persona = defs["ix_skills_owner_persona_id_personal"]
    assert "WHERE (owner_persona_id IS NOT NULL)" in by_persona, by_persona


def test_0093_migration_up_down_up_clean(migrated_db):
    """Reversibility: downgrade drops the index cleanly; re-upgrading
    re-creates it. No data involved — this migration touches only an
    index."""
    db = migrated_db("0093")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            row = conn.execute(
                sqlalchemy.text(
                    "SELECT 1 FROM pg_indexes WHERE tablename = 'skills' "
                    "AND indexname = 'ix_skills_owner_user_id_personal'"
                )
            ).one_or_none()
            assert row is not None

        command.downgrade(db.cfg, "0092")
        with engine.begin() as conn:
            row = conn.execute(
                sqlalchemy.text(
                    "SELECT 1 FROM pg_indexes WHERE tablename = 'skills' "
                    "AND indexname = 'ix_skills_owner_user_id_personal'"
                )
            ).one_or_none()
            assert row is None, "downgrade must drop the index"

        command.upgrade(db.cfg, "0093")
        with engine.begin() as conn:
            row = conn.execute(
                sqlalchemy.text(
                    "SELECT 1 FROM pg_indexes WHERE tablename = 'skills' "
                    "AND indexname = 'ix_skills_owner_user_id_personal'"
                )
            ).one_or_none()
            assert row is not None, "re-upgrading must re-create the index"
    finally:
        engine.dispose()


# ===========================================================================
# 0094 — Drop the blueprint's write-through columns
# ===========================================================================


def test_0094_drops_write_through_columns(db_engine):
    """At head: automations.enabled/status/last_run_at/last_error/
    conversation_id and automation_steps.next_run_at/delivery_conversation_id
    no longer exist — the instance/instance-step tables are the only copy."""
    inspector = sqlalchemy.inspect(db_engine)
    automation_cols = {c["name"] for c in inspector.get_columns("automations")}
    for col in ("enabled", "status", "last_run_at", "last_error", "conversation_id"):
        assert col not in automation_cols, f"automations.{col} must be dropped by migration 0094"

    step_cols = {c["name"] for c in inspector.get_columns("automation_steps")}
    for col in ("next_run_at", "delivery_conversation_id"):
        assert col not in step_cols, f"automation_steps.{col} must be dropped by migration 0094"

    # The instance-level tables still carry them — this migration moves the
    # readers, it does not remove the state itself.
    instance_cols = {c["name"] for c in inspector.get_columns("automation_instances")}
    for col in ("enabled", "status", "last_run_at", "last_error", "conversation_id"):
        assert col in instance_cols
    instance_step_cols = {c["name"] for c in inspector.get_columns("automation_instance_steps")}
    for col in ("next_run_at", "delivery_conversation_id"):
        assert col in instance_step_cols

    # The CHECK constraint on the dropped automations.status column is gone too.
    check_names = {c["name"] for c in inspector.get_check_constraints("automations")}
    assert "ck_automations_status" not in check_names


def test_0094_upgrade_raises_on_divergent_automation_and_instance(migrated_db):
    """Safety check (module docstring): a blueprint whose write-through
    enabled/status/last_run_at/last_error/conversation_id disagree with its
    (sole) instance's own values must refuse to drop the blueprint's
    columns — raising rather than silently discarding the real difference."""
    from alembic import command

    db = migrated_db("0093")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            blueprint_id = _insert_blueprint(conn, user_id=user_id)
            # The blueprint's own write-through column disagrees with what
            # we're about to give its instance.
            conn.execute(
                sqlalchemy.text("UPDATE automations SET status = 'active' WHERE id = :id"),
                {"id": str(blueprint_id)},
            )
            _insert_automation_instance(
                conn, blueprint_id=blueprint_id, user_id=user_id, status="error"
            )

        with pytest.raises(RuntimeError, match="diverges"):
            command.upgrade(db.cfg, "0094")
    finally:
        engine.dispose()
