"""Migration contract tests, part 6 of 8 (split from test_migrations.py)."""

import uuid

import pytest
import sqlalchemy
from alembic import command

from backend.tests.fixtures.migration_contracts import (
    _insert_audit_oauth_event_post_0096,
    _insert_audit_oauth_event_pre_0096,
    _insert_automation_block_full,
    _insert_automation_instance,
    _insert_automation_instance_step,
    _insert_automation_step_full,
    _insert_blueprint,
    _insert_oauth_server,
    _insert_role_and_user,
    _insert_trigger_webhook_row,
)


def test_0094_upgrade_raises_on_divergent_step_and_instance_step(migrated_db):
    """Same safety check, one level down: a blueprint step's next_run_at
    disagreeing with its matching instance-step's own value also refuses to
    drop the columns."""
    from datetime import UTC, datetime

    db = migrated_db("0093")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            blueprint_id = _insert_blueprint(conn, user_id=user_id)
            block_id = uuid.uuid4()
            _insert_automation_block_full(conn, block_id, kind="trigger", subtype="scheduled")
            step_id = _insert_automation_step_full(
                conn, blueprint_id, block_id, role="trigger", position=0
            )
            due_at = datetime.now(UTC)
            conn.execute(
                sqlalchemy.text("UPDATE automation_steps SET next_run_at = :n WHERE id = :id"),
                {"n": due_at, "id": str(step_id)},
            )
            instance_id = _insert_automation_instance(
                conn, blueprint_id=blueprint_id, user_id=user_id
            )
            # The instance-step's own cursor disagrees with the blueprint
            # step's — a divergence this migration must catch.
            _insert_automation_instance_step(
                conn, instance_id=instance_id, step_id=step_id, next_run_at=None
            )

        with pytest.raises(RuntimeError, match="diverges"):
            command.upgrade(db.cfg, "0094")
    finally:
        engine.dispose()


def test_0094_upgrade_succeeds_when_blueprint_and_instance_agree(migrated_db):
    """Positive control for the two divergence tests above: identical
    values on both sides upgrade cleanly — this is the shape the write-
    through discipline always produced in practice."""
    from datetime import UTC, datetime

    db = migrated_db("0093")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            blueprint_id = _insert_blueprint(conn, user_id=user_id)
            block_id = uuid.uuid4()
            _insert_automation_block_full(conn, block_id, kind="trigger", subtype="scheduled")
            step_id = _insert_automation_step_full(
                conn, blueprint_id, block_id, role="trigger", position=0
            )
            due_at = datetime.now(UTC)
            conn.execute(
                sqlalchemy.text("UPDATE automations SET status = 'error' WHERE id = :id"),
                {"id": str(blueprint_id)},
            )
            conn.execute(
                sqlalchemy.text("UPDATE automation_steps SET next_run_at = :n WHERE id = :id"),
                {"n": due_at, "id": str(step_id)},
            )
            instance_id = _insert_automation_instance(
                conn, blueprint_id=blueprint_id, user_id=user_id, status="error"
            )
            _insert_automation_instance_step(
                conn, instance_id=instance_id, step_id=step_id, next_run_at=due_at
            )

        command.upgrade(db.cfg, "0094")  # must not raise
        inspector = sqlalchemy.inspect(engine)
        assert "status" not in {c["name"] for c in inspector.get_columns("automations")}
    finally:
        engine.dispose()


def test_0094_downgrade_raises_if_private_blueprint_instance_count_is_not_one(migrated_db):
    """Downgrade safety check (module docstring): re-populating
    automations.enabled/etc. needs exactly ONE instance to read from — a
    private (user_id NOT NULL) blueprint with zero or several instances has
    no single value to reconstruct the dropped columns from."""

    db = migrated_db("head")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        # Zero instances.
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            _insert_blueprint(conn, user_id=user_id)

        with pytest.raises(RuntimeError, match="does not have exactly one instance"):
            command.downgrade(db.cfg, "0093")
    finally:
        engine.dispose()


def test_0094_downgrade_raises_if_private_blueprint_has_two_instances(migrated_db):

    db = migrated_db("head")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_a = _insert_role_and_user(conn)
            user_b = _insert_role_and_user(conn)
            blueprint_id = _insert_blueprint(conn, user_id=user_a)
            _insert_automation_instance(conn, blueprint_id=blueprint_id, user_id=user_a)
            _insert_automation_instance(conn, blueprint_id=blueprint_id, user_id=user_b)

        with pytest.raises(RuntimeError, match="does not have exactly one instance"):
            command.downgrade(db.cfg, "0093")
    finally:
        engine.dispose()


def test_0094_downgrade_does_not_check_admin_blueprint_with_zero_instances(migrated_db):
    """An admin blueprint (user_id IS NULL) with zero instances — the only
    shape reachable today, nothing enables one yet — must NOT trip this
    migration's instance-count guard: downgrading past migration 0090
    already refuses any user_id IS NULL row on ITS own terms, so this
    migration has nothing to additionally enforce for one."""

    db = migrated_db("head")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            _insert_blueprint(conn, user_id=None)

        command.downgrade(db.cfg, "0093")  # must not raise
        inspector = sqlalchemy.inspect(engine)
        assert "status" in {c["name"] for c in inspector.get_columns("automations")}
    finally:
        engine.dispose()


def test_0094_migration_up_down_up_clean(migrated_db):
    """Reversibility: downgrade re-adds every dropped column/index/
    constraint and re-populates them from the (sole) instance/instance-step;
    re-upgrading drops them again cleanly."""
    from datetime import UTC, datetime

    db = migrated_db("0093")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            blueprint_id = _insert_blueprint(conn, user_id=user_id)
            block_id = uuid.uuid4()
            _insert_automation_block_full(conn, block_id, kind="trigger", subtype="scheduled")
            step_id = _insert_automation_step_full(
                conn, blueprint_id, block_id, role="trigger", position=0
            )
            due_at = datetime.now(UTC)
            conn.execute(
                sqlalchemy.text(
                    "UPDATE automations SET status = 'error', last_error = 'boom' WHERE id = :id"
                ),
                {"id": str(blueprint_id)},
            )
            conn.execute(
                sqlalchemy.text("UPDATE automation_steps SET next_run_at = :n WHERE id = :id"),
                {"n": due_at, "id": str(step_id)},
            )
            instance_id = _insert_automation_instance(
                conn,
                blueprint_id=blueprint_id,
                user_id=user_id,
                status="error",
                last_error="boom",
            )
            _insert_automation_instance_step(
                conn, instance_id=instance_id, step_id=step_id, next_run_at=due_at
            )

        # --- up (drop) ------------------------------------------------------
        command.upgrade(db.cfg, "0094")
        inspector = sqlalchemy.inspect(engine)
        assert "status" not in {c["name"] for c in inspector.get_columns("automations")}
        assert "next_run_at" not in {c["name"] for c in inspector.get_columns("automation_steps")}

        # --- down (re-add + re-populate) ------------------------------------
        command.downgrade(db.cfg, "0093")
        inspector = sqlalchemy.inspect(engine)
        automation_cols = {c["name"] for c in inspector.get_columns("automations")}
        for col in ("enabled", "status", "last_run_at", "last_error", "conversation_id"):
            assert col in automation_cols
        step_cols = {c["name"] for c in inspector.get_columns("automation_steps")}
        for col in ("next_run_at", "delivery_conversation_id"):
            assert col in step_cols

        with engine.begin() as conn:
            automation_row = conn.execute(
                sqlalchemy.text("SELECT status, last_error FROM automations WHERE id = :id"),
                {"id": str(blueprint_id)},
            ).one()
            step_row = conn.execute(
                sqlalchemy.text("SELECT next_run_at FROM automation_steps WHERE id = :id"),
                {"id": str(step_id)},
            ).one()
        assert automation_row.status == "error"
        assert automation_row.last_error == "boom"
        assert step_row.next_run_at is not None

        # --- up again ---------------------------------------------------------
        command.upgrade(db.cfg, "0094")
        inspector = sqlalchemy.inspect(engine)
        assert "status" not in {c["name"] for c in inspector.get_columns("automations")}
        assert "next_run_at" not in {c["name"] for c in inspector.get_columns("automation_steps")}
    finally:
        engine.dispose()


def test_0095_shape_composite_unique_and_admin_actions_check(db_engine):
    """At head: automation_trigger_webhooks/automation_delivery_webhooks
    carry UNIQUE(instance_id, step_id) instead of a bare UNIQUE(step_id);
    webhook_id stays UNIQUE; the admin_actions CHECK includes this change's
    seven new action types."""
    inspector = sqlalchemy.inspect(db_engine)

    for table, old_uq, new_uq in (
        (
            "automation_trigger_webhooks",
            "uq_automation_trigger_webhooks_step_id",
            "uq_automation_trigger_webhooks_instance_step",
        ),
        (
            "automation_delivery_webhooks",
            "uq_automation_delivery_webhooks_step_id",
            "uq_automation_delivery_webhooks_instance_step",
        ),
    ):
        uq_names = {c["name"] for c in inspector.get_unique_constraints(table)}
        assert old_uq not in uq_names, f"{table}.{old_uq} must be dropped by migration 0095"
        assert new_uq in uq_names, f"{table} must carry {new_uq} at head"
        new_uq_cols = next(
            c["column_names"]
            for c in inspector.get_unique_constraints(table)
            if c["name"] == new_uq
        )
        assert set(new_uq_cols) == {"instance_id", "step_id"}

    trigger_uq_names = {
        c["name"] for c in inspector.get_unique_constraints("automation_trigger_webhooks")
    }
    # webhook_id's uniqueness may be expressed as a UNIQUE constraint or a
    # unique index depending on how SQLAlchemy/Postgres materialized the
    # bare `unique=True` column — check both.
    trigger_indexes = inspector.get_indexes("automation_trigger_webhooks")
    webhook_id_unique_index = any(
        idx["unique"] and idx["column_names"] == ["webhook_id"] for idx in trigger_indexes
    )
    assert webhook_id_unique_index or "webhook_id" in trigger_uq_names, (
        "automation_trigger_webhooks.webhook_id must stay UNIQUE — untouched by migration 0095"
    )

    check_names = {c["name"] for c in inspector.get_check_constraints("audit_admin_actions")}
    assert "ck_audit_admin_actions_action_type" in check_names
    with db_engine.connect() as conn:
        check_sql = conn.execute(
            sqlalchemy.text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_audit_admin_actions_action_type'"
            )
        ).scalar_one()
    for value in (
        "blueprint_created",
        "blueprint_updated",
        "blueprint_deleted",
        "blueprint_published",
        "blueprint_unpublished",
        "persona_automation_attached",
        "persona_automation_detached",
    ):
        assert value in check_sql, f"{value} must be in ck_audit_admin_actions_action_type at head"


def test_0095_upgrade_raises_if_step_id_set_with_null_instance_id(migrated_db):
    """Safety guard (module docstring): a row with step_id set but
    instance_id still NULL (a hypothetical un-backfilled legacy row) must
    refuse to relax the UNIQUE key — two such rows sharing a step_id would
    not collide under (instance_id, step_id), silently reintroducing the
    exact ambiguity the old step-only fallback existed to resolve."""

    db = migrated_db("0094")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            blueprint_id = _insert_blueprint(conn, user_id=user_id)
            block_id = uuid.uuid4()
            _insert_automation_block_full(conn, block_id, kind="trigger", subtype="webhook")
            step_id = _insert_automation_step_full(
                conn, blueprint_id, block_id, role="trigger", position=0
            )
            # step_id set, instance_id left NULL — the un-backfilled shape.
            _insert_trigger_webhook_row(
                conn, automation_id=blueprint_id, step_id=step_id, instance_id=None
            )

        with pytest.raises(RuntimeError, match="instance_id still NULL"):
            command.upgrade(db.cfg, "0095")
    finally:
        engine.dispose()


def test_0095_upgrade_succeeds_when_every_row_carries_instance_id(migrated_db):
    """Positive control: every step-keyed row already carries a real
    instance_id (the normal shape) — upgrade proceeds cleanly."""

    db = migrated_db("0094")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            blueprint_id = _insert_blueprint(conn, user_id=user_id)
            block_id = uuid.uuid4()
            _insert_automation_block_full(conn, block_id, kind="trigger", subtype="webhook")
            step_id = _insert_automation_step_full(
                conn, blueprint_id, block_id, role="trigger", position=0
            )
            instance_id = _insert_automation_instance(
                conn, blueprint_id=blueprint_id, user_id=user_id
            )
            _insert_trigger_webhook_row(
                conn, automation_id=blueprint_id, step_id=step_id, instance_id=instance_id
            )

        command.upgrade(db.cfg, "0095")  # must not raise
        inspector = sqlalchemy.inspect(engine)
        uq_names = {
            c["name"] for c in inspector.get_unique_constraints("automation_trigger_webhooks")
        }
        assert "uq_automation_trigger_webhooks_instance_step" in uq_names
    finally:
        engine.dispose()


def test_0095_second_instance_can_now_mint_credential_for_same_step(migrated_db):
    """The behavioural point of this migration, at the schema level: two
    DIFFERENT instances of one shared blueprint can each hold a row for the
    SAME step_id — impossible under the pre-0095 UNIQUE(step_id)."""

    db = migrated_db("head")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_a = _insert_role_and_user(conn)
            user_b = _insert_role_and_user(conn)
            blueprint_id = _insert_blueprint(conn, user_id=None, display_name="shared")
            block_id = uuid.uuid4()
            _insert_automation_block_full(conn, block_id, kind="trigger", subtype="webhook")
            step_id = _insert_automation_step_full(
                conn, blueprint_id, block_id, role="trigger", position=0
            )
            instance_a = _insert_automation_instance(
                conn, blueprint_id=blueprint_id, user_id=user_a
            )
            instance_b = _insert_automation_instance(
                conn, blueprint_id=blueprint_id, user_id=user_b
            )
            # Same step_id, two different instance_ids — must both succeed.
            _insert_trigger_webhook_row(
                conn, automation_id=blueprint_id, step_id=step_id, instance_id=instance_a
            )
            _insert_trigger_webhook_row(
                conn, automation_id=blueprint_id, step_id=step_id, instance_id=instance_b
            )

        with engine.connect() as conn:
            count = conn.execute(
                sqlalchemy.text(
                    "SELECT COUNT(*) FROM automation_trigger_webhooks WHERE step_id = :s"
                ),
                {"s": str(step_id)},
            ).scalar_one()
        assert count == 2
    finally:
        engine.dispose()


def test_0095_downgrade_raises_if_step_id_shared_by_two_instances(migrated_db):
    """Downgrade safety guard: restoring the per-column UNIQUE(step_id)
    would violate it once two instances share a step_id (exactly the new
    shape this migration enables) — must refuse, naming the collision,
    rather than attempting a doomed CREATE UNIQUE INDEX."""

    db = migrated_db("head")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_a = _insert_role_and_user(conn)
            user_b = _insert_role_and_user(conn)
            blueprint_id = _insert_blueprint(conn, user_id=None, display_name="shared")
            block_id = uuid.uuid4()
            _insert_automation_block_full(conn, block_id, kind="trigger", subtype="webhook")
            step_id = _insert_automation_step_full(
                conn, blueprint_id, block_id, role="trigger", position=0
            )
            instance_a = _insert_automation_instance(
                conn, blueprint_id=blueprint_id, user_id=user_a
            )
            instance_b = _insert_automation_instance(
                conn, blueprint_id=blueprint_id, user_id=user_b
            )
            _insert_trigger_webhook_row(
                conn, automation_id=blueprint_id, step_id=step_id, instance_id=instance_a
            )
            _insert_trigger_webhook_row(
                conn, automation_id=blueprint_id, step_id=step_id, instance_id=instance_b
            )

        with pytest.raises(RuntimeError, match="rows sharing"):
            command.downgrade(db.cfg, "0094")
    finally:
        engine.dispose()


def test_0095_migration_up_down_up_clean(migrated_db):
    """A normal, single-instance shape (the overwhelming common case) round-
    trips cleanly: up (relax key) -> down (restore key) -> up again."""

    db = migrated_db("0094")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            blueprint_id = _insert_blueprint(conn, user_id=user_id)
            block_id = uuid.uuid4()
            _insert_automation_block_full(conn, block_id, kind="trigger", subtype="webhook")
            step_id = _insert_automation_step_full(
                conn, blueprint_id, block_id, role="trigger", position=0
            )
            instance_id = _insert_automation_instance(
                conn, blueprint_id=blueprint_id, user_id=user_id
            )
            _insert_trigger_webhook_row(
                conn, automation_id=blueprint_id, step_id=step_id, instance_id=instance_id
            )

        command.upgrade(db.cfg, "0095")
        command.downgrade(db.cfg, "0094")
        inspector = sqlalchemy.inspect(engine)
        uq_names = {
            c["name"] for c in inspector.get_unique_constraints("automation_trigger_webhooks")
        }
        assert "uq_automation_trigger_webhooks_step_id" in uq_names
        assert "uq_automation_trigger_webhooks_instance_step" not in uq_names

        command.upgrade(db.cfg, "0095")
        inspector = sqlalchemy.inspect(engine)
        uq_names = {
            c["name"] for c in inspector.get_unique_constraints("automation_trigger_webhooks")
        }
        assert "uq_automation_trigger_webhooks_instance_step" in uq_names
    finally:
        engine.dispose()


def test_0096_backfills_mcp_server_name_for_existing_rows(migrated_db):
    """A row written before this migration (no ``mcp_server_name`` column)
    must have it backfilled from its (still-live, since the old FK never
    allowed a dangling id) ``mcp_servers.name`` on upgrade."""

    db = migrated_db("0095")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            server_id = _insert_oauth_server(conn, name="pre-existing-server")
            event_id = _insert_audit_oauth_event_pre_0096(
                conn, user_id=user_id, mcp_server_id=server_id
            )

        command.upgrade(db.cfg, "0096")

        with engine.begin() as conn:
            row = conn.execute(
                sqlalchemy.text(
                    "SELECT mcp_server_id, mcp_server_name FROM audit_oauth_events WHERE id = :id"
                ),
                {"id": str(event_id)},
            ).one()
        assert row.mcp_server_id == server_id
        assert row.mcp_server_name == "pre-existing-server"
    finally:
        engine.dispose()


def test_0096_fk_exists_and_set_null_on_server_delete(migrated_db):
    """The FK itself: audit_oauth_events.mcp_server_id -> mcp_servers.id,
    ON DELETE SET NULL. Real end-to-end proof: insert an event tagged with
    a REAL server, delete that server directly, and confirm the event
    survives with mcp_server_id cleared and mcp_server_name intact —
    exactly the shape that was a bare ForeignKeyViolationError before this
    migration."""

    db = migrated_db("head")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        inspector = sqlalchemy.inspect(engine)
        fks = inspector.get_foreign_keys("audit_oauth_events")
        server_fks = [fk for fk in fks if fk["referred_table"] == "mcp_servers"]
        assert len(server_fks) == 1, f"expected exactly one FK to mcp_servers, got {server_fks}"
        assert server_fks[0]["constrained_columns"] == ["mcp_server_id"]
        assert server_fks[0]["name"] == "fk_audit_oauth_events_mcp_server_id"
        # SQLAlchemy's reflected "ondelete" is uppercase.
        assert (server_fks[0].get("options") or {}).get("ondelete") == "SET NULL"

        # The pre-existing index survives untouched.
        index_names = {ix["name"] for ix in inspector.get_indexes("audit_oauth_events")}
        assert "ix_audit_oauth_events_mcp_server_id" in index_names

        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            server_id = _insert_oauth_server(conn, name="deletable-server")
            event_id = _insert_audit_oauth_event_post_0096(
                conn, user_id=user_id, mcp_server_id=server_id, mcp_server_name="deletable-server"
            )

        # The delete that used to 500 with a raw ForeignKeyViolationError.
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM mcp_servers WHERE id = :id"), {"id": str(server_id)}
            )

        with engine.begin() as conn:
            row = conn.execute(
                sqlalchemy.text(
                    "SELECT mcp_server_id, mcp_server_name FROM audit_oauth_events WHERE id = :id"
                ),
                {"id": str(event_id)},
            ).one()
        assert row.mcp_server_id is None, (
            "the audit row must survive its server's deletion with mcp_server_id cleared, "
            "not the audit row itself being deleted (append-only invariant)"
        )
        assert row.mcp_server_name == "deletable-server"
    finally:
        engine.dispose()


def test_0096_downgrade_aborts_when_a_row_has_been_set_null(migrated_db):
    """Once this migration's own SET NULL has fired for even one row,
    downgrade must refuse — restoring the NOT NULL FK would either violate
    the constraint or require fabricating an mcp_server_id, and this table
    is append-only (never delete/invent audit history to allow a
    downgrade)."""

    db = migrated_db("head")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            server_id = _insert_oauth_server(conn, name="will-be-deleted")
            _insert_audit_oauth_event_post_0096(
                conn, user_id=user_id, mcp_server_id=server_id, mcp_server_name="will-be-deleted"
            )
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM mcp_servers WHERE id = :id"), {"id": str(server_id)}
            )

        with pytest.raises(RuntimeError, match="Downgrade aborted"):
            command.downgrade(db.cfg, "0095")
    finally:
        engine.dispose()


def test_0096_migration_up_down_up_clean_when_no_orphans(migrated_db):
    """The common case — no server has ever been deleted out from under an
    audit row — round-trips cleanly: up -> down (restores NOT NULL + the
    original unnamed FK, drops mcp_server_name) -> up again (re-adds and
    re-backfills mcp_server_name)."""

    db = migrated_db("0095")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            server_id = _insert_oauth_server(conn, name="survives-round-trip")
            event_id = _insert_audit_oauth_event_pre_0096(
                conn, user_id=user_id, mcp_server_id=server_id
            )

        command.upgrade(db.cfg, "0096")
        command.downgrade(db.cfg, "0095")

        inspector = sqlalchemy.inspect(engine)
        columns = {c["name"] for c in inspector.get_columns("audit_oauth_events")}
        assert "mcp_server_name" not in columns
        with engine.begin() as conn:
            col = conn.execute(
                sqlalchemy.text(
                    "SELECT is_nullable FROM information_schema.columns "
                    "WHERE table_name = 'audit_oauth_events' AND column_name = 'mcp_server_id'"
                )
            ).scalar_one()
        assert col == "NO"
        fks = inspector.get_foreign_keys("audit_oauth_events")
        server_fks = [fk for fk in fks if fk["referred_table"] == "mcp_servers"]
        assert len(server_fks) == 1
        assert (server_fks[0].get("options") or {}).get("ondelete") is None

        command.upgrade(db.cfg, "0096")
        inspector = sqlalchemy.inspect(engine)
        columns = {c["name"] for c in inspector.get_columns("audit_oauth_events")}
        assert "mcp_server_name" in columns
        with engine.begin() as conn:
            row = conn.execute(
                sqlalchemy.text("SELECT mcp_server_name FROM audit_oauth_events WHERE id = :id"),
                {"id": str(event_id)},
            ).one()
        assert row.mcp_server_name == "survives-round-trip", (
            "re-upgrading must re-backfill mcp_server_name from the still-live server row"
        )
    finally:
        engine.dispose()


# ===========================================================================
# 0097 — local accounts: schema for password-based login alongside SSO
#
# ===========================================================================


def test_0097_users_columns_and_check_constraint(db_engine):
    """users gains auth_source/password_hash/credential_version; sso_subject
    becomes nullable with a partial unique index instead of a plain UNIQUE."""
    inspector = sqlalchemy.inspect(db_engine)
    columns = {c["name"]: c for c in inspector.get_columns("users")}
    assert columns["auth_source"]["nullable"] is False
    assert columns["sso_subject"]["nullable"] is True
    assert columns["password_hash"]["nullable"] is True
    assert columns["credential_version"]["nullable"] is False

    unique_names = {c["name"] for c in inspector.get_unique_constraints("users")}
    assert "users_sso_subject_key" not in unique_names

    index_names = {ix["name"] for ix in inspector.get_indexes("users")}
    assert "uq_users_sso_subject" in index_names

    with db_engine.connect() as conn:
        checkdef = conn.execute(
            sqlalchemy.text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_users_auth_source'"
            )
        ).scalar_one()
    assert "'local'" in checkdef
    assert "'oidc'" in checkdef


def test_0097_users_is_bootstrap_admin_column_and_partial_unique_index(db_engine):
    """Users gains is_bootstrap_admin (migration
    0097 amendment) — NOT NULL, defaults false, with a partial unique
    index enforcing at most one TRUE row across the whole table."""
    inspector = sqlalchemy.inspect(db_engine)
    columns = {c["name"]: c for c in inspector.get_columns("users")}
    assert columns["is_bootstrap_admin"]["nullable"] is False

    index_names = {ix["name"] for ix in inspector.get_indexes("users")}
    assert "uq_users_is_bootstrap_admin" in index_names

    with db_engine.connect() as conn:
        indexdef = conn.execute(
            sqlalchemy.text(
                "SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_users_is_bootstrap_admin'"
            )
        ).scalar_one()
    assert "UNIQUE" in indexdef.upper()
    assert "is_bootstrap_admin" in indexdef


def test_0097_web_sessions_credential_version_column(db_engine):
    inspector = sqlalchemy.inspect(db_engine)
    columns = {c["name"]: c for c in inspector.get_columns("web_sessions")}
    assert columns["credential_version"]["nullable"] is False


def test_0097_user_setup_tokens_table_shape(db_engine):
    inspector = sqlalchemy.inspect(db_engine)
    assert "user_setup_tokens" in inspector.get_table_names()
    columns = {c["name"]: c for c in inspector.get_columns("user_setup_tokens")}
    assert set(columns) == {
        "id",
        "user_id",
        "token_hash",
        "expires_at",
        "used_at",
        "created_at",
    }
    assert columns["used_at"]["nullable"] is True
    fks = inspector.get_foreign_keys("user_setup_tokens")
    assert len(fks) == 1
    assert fks[0]["referred_table"] == "users"
    assert fks[0]["options"].get("ondelete") == "CASCADE"
    unique_column_names = {
        col
        for uc in inspector.get_unique_constraints("user_setup_tokens")
        for col in uc["column_names"]
    }
    unique_names = {c["name"] for c in inspector.get_unique_constraints("user_setup_tokens")}
    assert "token_hash" in unique_column_names or "token_hash" in unique_names


def test_0097_tenant_config_auth_sources_default_and_check(db_engine):
    inspector = sqlalchemy.inspect(db_engine)
    columns = {c["name"]: c for c in inspector.get_columns("tenant_config")}
    assert columns["auth_sources"]["nullable"] is False

    with db_engine.connect() as conn:
        checkdef = conn.execute(
            sqlalchemy.text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_tenant_config_auth_sources'"
            )
        ).scalar_one()
    for value in ("local", "oidc", "both"):
        assert f"'{value}'" in checkdef


def test_0097_backfills_oidc_for_deployment_with_oidc_issuer_already_set(migrated_db):
    """A pre-existing tenant_config row with oidc_issuer already set is
    promoted from the ADD COLUMN default ('local') to 'oidc' — an existing
    OIDC-only deployment must not silently start accepting local logins."""

    db = migrated_db("0096")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        config_id = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO tenant_config (id, tenant_name, app_display_name, oidc_issuer) "
                    "VALUES (:id, 'Test', 'Test', 'https://idp.example.com')"
                ),
                {"id": str(config_id)},
            )

        command.upgrade(db.cfg, "0097")

        with engine.begin() as conn:
            auth_sources = conn.execute(
                sqlalchemy.text("SELECT auth_sources FROM tenant_config WHERE id = :id"),
                {"id": str(config_id)},
            ).scalar_one()
        assert auth_sources == "oidc"
    finally:
        engine.dispose()
