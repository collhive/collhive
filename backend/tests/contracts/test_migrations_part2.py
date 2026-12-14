"""Migration contract tests, part 2 of 8 (split from test_migrations.py)."""

import uuid

import pytest
import sqlalchemy
from alembic import command

from backend.tests.fixtures.migration_contracts import (
    _insert_automation_block_full,
    _insert_automation_instance,
    _insert_automation_step_full,
    _insert_blueprint,
    _insert_full_skill_stack,
    _insert_mcp_server,
    _insert_role_and_user,
    _insert_role_user_and_automation,
    _insert_skill_head,
    _insert_skill_tool,
)


def test_automation_trigger_webhooks_auth_type_check_rejects_bogus_value(db_engine):
    """ck_automation_trigger_webhooks_auth_type rejects any value outside {token, hmac}."""
    with db_engine.begin() as conn:
        automation_id = _insert_role_user_and_automation(conn)
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_trigger_webhooks "
                    "(id, webhook_id, automation_id, secret_hash, auth_type) "
                    "VALUES (gen_random_uuid(), 'wh-bad-5', :a, 'deadbeef', 'basic')"
                ),
                {"a": str(automation_id)},
            )
        savepoint.rollback()


# ---------------------------------------------------------------------------
# automation_delivery_webhooks — OUTBOUND delivery webhook (migration 0072).
# Unlike automation_trigger_webhooks, encrypted_secret is
# ALWAYS NOT NULL (both auth_type values reversibly encrypt — CollHive must
# send/sign with it) and there is no secret_hash column at all; only
# signature_header is shape-constrained by auth_type.
# ---------------------------------------------------------------------------


def test_automation_delivery_webhooks_auth_shape_check_accepts_valid_token_row(db_engine):
    """A well-formed token row (encrypted_secret set, signature_header NULL) is accepted."""
    with db_engine.begin() as conn:
        automation_id = _insert_role_user_and_automation(conn)
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO automation_delivery_webhooks "
                "(id, automation_id, target_url, auth_type, encrypted_secret) "
                "VALUES (gen_random_uuid(), :a, 'https://example.com/hook', 'token', "
                "pgp_sym_encrypt('shh', 'test-dek'))"
            ),
            {"a": str(automation_id)},
        )
        count = conn.execute(
            sqlalchemy.text(
                "SELECT COUNT(*) FROM automation_delivery_webhooks WHERE automation_id = :a"
            ),
            {"a": str(automation_id)},
        ).scalar()
        assert count == 1


def test_automation_delivery_webhooks_auth_shape_check_accepts_valid_hmac_row(db_engine):
    """A well-formed hmac row (encrypted_secret + signature_header both set) is accepted."""
    with db_engine.begin() as conn:
        automation_id = _insert_role_user_and_automation(conn)
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO automation_delivery_webhooks "
                "(id, automation_id, target_url, auth_type, encrypted_secret, signature_header) "
                "VALUES (gen_random_uuid(), :a, 'https://example.com/hook', 'hmac', "
                "pgp_sym_encrypt('shh', 'test-dek'), 'X-CollHive-Signature')"
            ),
            {"a": str(automation_id)},
        )
        count = conn.execute(
            sqlalchemy.text(
                "SELECT COUNT(*) FROM automation_delivery_webhooks WHERE automation_id = :a"
            ),
            {"a": str(automation_id)},
        ).scalar()
        assert count == 1


def test_automation_delivery_webhooks_auth_shape_rejects_hmac_without_signature_header(db_engine):
    """ck_automation_delivery_webhooks_auth_shape rejects an hmac row missing signature_header."""
    with db_engine.begin() as conn:
        automation_id = _insert_role_user_and_automation(conn)
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_delivery_webhooks "
                    "(id, automation_id, target_url, auth_type, encrypted_secret) "
                    "VALUES (gen_random_uuid(), :a, 'https://example.com/hook', 'hmac', "
                    "pgp_sym_encrypt('shh', 'test-dek'))"
                ),
                {"a": str(automation_id)},
            )
        savepoint.rollback()


def test_automation_delivery_webhooks_auth_shape_rejects_token_with_signature_header(db_engine):
    """ck_automation_delivery_webhooks_auth_shape rejects a token row that also carries a
    signature_header (the two modes are mutually exclusive on this column)."""
    with db_engine.begin() as conn:
        automation_id = _insert_role_user_and_automation(conn)
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_delivery_webhooks "
                    "(id, automation_id, target_url, auth_type, encrypted_secret, "
                    "signature_header) "
                    "VALUES (gen_random_uuid(), :a, 'https://example.com/hook', 'token', "
                    "pgp_sym_encrypt('shh', 'test-dek'), 'X-CollHive-Signature')"
                ),
                {"a": str(automation_id)},
            )
        savepoint.rollback()


def test_automation_delivery_webhooks_encrypted_secret_not_null_for_token(db_engine):
    """encrypted_secret is NOT NULL at the column level for EVERY auth_type
    (unlike the inbound trigger table's secret_hash/encrypted_secret split)
    — a token row with no encrypted_secret is rejected."""
    with db_engine.begin() as conn:
        automation_id = _insert_role_user_and_automation(conn)
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_delivery_webhooks "
                    "(id, automation_id, target_url, auth_type) "
                    "VALUES (gen_random_uuid(), :a, 'https://example.com/hook', 'token')"
                ),
                {"a": str(automation_id)},
            )
        savepoint.rollback()


def test_automation_delivery_webhooks_auth_type_check_rejects_bogus_value(db_engine):
    """ck_automation_delivery_webhooks_auth_type rejects any value outside {token, hmac}."""
    with db_engine.begin() as conn:
        automation_id = _insert_role_user_and_automation(conn)
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_delivery_webhooks "
                    "(id, automation_id, target_url, auth_type, encrypted_secret) "
                    "VALUES (gen_random_uuid(), :a, 'https://example.com/hook', 'basic', "
                    "pgp_sym_encrypt('shh', 'test-dek'))"
                ),
                {"a": str(automation_id)},
            )
        savepoint.rollback()


def test_automation_delivery_webhooks_automation_id_no_longer_unique(db_engine):
    """automation_id is NO LONGER UNIQUE (migration 0076 — re-keyed
        to step_id, to support N delivery steps per automation
    eventually). A second row for the same automation_id (distinct step_id) is
    now ACCEPTED — the opposite of the pre-0076 behaviour."""
    with db_engine.begin() as conn:
        automation_id = _insert_role_user_and_automation(conn)
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO automation_delivery_webhooks "
                "(id, automation_id, target_url, auth_type, encrypted_secret) "
                "VALUES (gen_random_uuid(), :a, 'https://example.com/hook', 'token', "
                "pgp_sym_encrypt('shh', 'test-dek'))"
            ),
            {"a": str(automation_id)},
        )
        # A second row for the SAME automation_id no longer raises.
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO automation_delivery_webhooks "
                "(id, automation_id, target_url, auth_type, encrypted_secret) "
                "VALUES (gen_random_uuid(), :a, 'https://example.com/second-hook', 'token', "
                "pgp_sym_encrypt('shh', 'test-dek'))"
            ),
            {"a": str(automation_id)},
        )
        count = conn.execute(
            sqlalchemy.text(
                "SELECT COUNT(*) FROM automation_delivery_webhooks WHERE automation_id = :a"
            ),
            {"a": str(automation_id)},
        ).scalar()
        assert count == 2


def test_automation_delivery_webhooks_step_id_unique(db_engine):
    """``(instance_id, step_id)`` (migration `0095` — see
    that migration's own module docstring) is the row's real identity key
    at head — a second row for the SAME instance pointing at the same step
    is rejected, even though ``automation_id``/``step_id`` alone may repeat
    across different instances (see
    ``test_0095_second_instance_can_now_mint_credential_for_same_step``
    for the positive case this negative case is the mirror of). Earlier,
    ``step_id`` ALONE was the 1:1 key (migration
        `0076`) — this test's name is kept for continuity but its body now
    proves the CURRENT (narrower) invariant."""
    with db_engine.begin() as conn:
        user_id = _insert_role_and_user(conn)
        automation_id = _insert_blueprint(conn, user_id=user_id)
        instance_id = _insert_automation_instance(conn, blueprint_id=automation_id, user_id=user_id)
        block_id = uuid.uuid4()
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO automation_blocks (id, kind, subtype, display_name) "
                "VALUES (:id, 'delivery', 'webhook', 'Webhook Delivery')"
            ),
            {"id": str(block_id)},
        )
        step_id = uuid.uuid4()
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO automation_steps (id, automation_id, block_id, role, position) "
                "VALUES (:id, :automation_id, :block_id, 'delivery', 0)"
            ),
            {"id": str(step_id), "automation_id": str(automation_id), "block_id": str(block_id)},
        )
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO automation_delivery_webhooks "
                "(id, automation_id, instance_id, step_id, target_url, auth_type, "
                "encrypted_secret) "
                "VALUES (gen_random_uuid(), :a, :i, :s, 'https://example.com/hook', 'token', "
                "pgp_sym_encrypt('shh', 'test-dek'))"
            ),
            {"a": str(automation_id), "i": str(instance_id), "s": str(step_id)},
        )
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_delivery_webhooks "
                    "(id, automation_id, instance_id, step_id, target_url, auth_type, "
                    "encrypted_secret) "
                    "VALUES (gen_random_uuid(), :a, :i, :s, 'https://example.com/second', "
                    "'token', pgp_sym_encrypt('shh', 'test-dek'))"
                ),
                {"a": str(automation_id), "i": str(instance_id), "s": str(step_id)},
            )
        savepoint.rollback()


# ---------------------------------------------------------------------------
# Migration 0076 — automation graph model: the webhook
# step_id backfill + the automations.next_run_at -> trigger-step next_run_at
# backfill, verified as a genuine pre-0076 -> 0076 data migration (not just
# ORM insert-after-the-fact).
# ---------------------------------------------------------------------------


def test_graph_schema_migration_backfills_step_id_and_next_run_at(migrated_db):
    """Migration 0076: existing automation_trigger_webhooks / automation_delivery_webhooks
    rows (keyed only by automation_id, pre-0076 shape) get step_id backfilled to
    their automation's single trigger/delivery step, and automations.next_run_at
    is copied onto that trigger step's new next_run_at column — while
    automations.next_run_at itself is left populated and untouched."""
    from datetime import UTC, datetime

    # Land on the schema exactly as it existed before 0076.
    db = migrated_db("0075")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        trigger_block_id = uuid.uuid4()
        delivery_block_id = uuid.uuid4()
        next_run = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_blocks (id, kind, subtype, display_name) "
                    "VALUES (:id, 'trigger', 'webhook', 'Webhook Trigger')"
                ),
                {"id": str(trigger_block_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_blocks (id, kind, subtype, display_name) "
                    "VALUES (:id, 'delivery', 'webhook', 'Webhook Delivery')"
                ),
                {"id": str(delivery_block_id)},
            )
            automation_id = _insert_role_user_and_automation(conn)
            conn.execute(
                sqlalchemy.text("UPDATE automations SET next_run_at = :t WHERE id = :id"),
                {"t": next_run, "id": str(automation_id)},
            )
            trigger_step_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_steps (id, automation_id, block_id, role, position) "
                    "VALUES (:id, :automation_id, :block_id, 'trigger', 0)"
                ),
                {
                    "id": str(trigger_step_id),
                    "automation_id": str(automation_id),
                    "block_id": str(trigger_block_id),
                },
            )
            delivery_step_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_steps (id, automation_id, block_id, role, position) "
                    "VALUES (:id, :automation_id, :block_id, 'delivery', 1)"
                ),
                {
                    "id": str(delivery_step_id),
                    "automation_id": str(automation_id),
                    "block_id": str(delivery_block_id),
                },
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_trigger_webhooks "
                    "(id, webhook_id, automation_id, secret_hash, auth_type) "
                    "VALUES (gen_random_uuid(), :w, :a, 'hash', 'token')"
                ),
                {"w": f"whk-{uuid.uuid4()}", "a": str(automation_id)},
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

        # --- upgrade to 0076: backfill happens ----------------------------------
        command.upgrade(db.cfg, "0076")
        with engine.begin() as conn:
            trigger_webhook_row = conn.execute(
                sqlalchemy.text(
                    "SELECT step_id FROM automation_trigger_webhooks WHERE automation_id = :a"
                ),
                {"a": str(automation_id)},
            ).one()
            assert str(trigger_webhook_row.step_id) == str(trigger_step_id)

            delivery_webhook_row = conn.execute(
                sqlalchemy.text(
                    "SELECT step_id FROM automation_delivery_webhooks WHERE automation_id = :a"
                ),
                {"a": str(automation_id)},
            ).one()
            assert str(delivery_webhook_row.step_id) == str(delivery_step_id)

            trigger_step_row = conn.execute(
                sqlalchemy.text("SELECT next_run_at FROM automation_steps WHERE id = :id"),
                {"id": str(trigger_step_id)},
            ).one()
            assert trigger_step_row.next_run_at == next_run

            delivery_step_row = conn.execute(
                sqlalchemy.text("SELECT next_run_at FROM automation_steps WHERE id = :id"),
                {"id": str(delivery_step_id)},
            ).one()
            assert delivery_step_row.next_run_at is None

            # automations.next_run_at is left populated (old scheduler still
            # reads it exclusively).
            automation_row = conn.execute(
                sqlalchemy.text("SELECT next_run_at FROM automations WHERE id = :id"),
                {"id": str(automation_id)},
            ).one()
            assert automation_row.next_run_at == next_run
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Migration 0078 — re-key per-automation runtime state onto the owning step
#: the RE-backfill (not just 0076's one-time copy — proves
# the migration reads live automations.next_run_at/delivery_conversation_id
# at 0078-upgrade time, not stale 0076-era step values) + both columns
# dropped from automations + downgrade restores them from the steps.
# ---------------------------------------------------------------------------


def test_step_owned_runtime_state_migration_backfills_both_directions(migrated_db):
    """Migration 0078: automation_steps.next_run_at is RE-backfilled from the
    (possibly drifted-since-0076) automations.next_run_at onto the LOWEST-
    POSITION trigger step (a second trigger step on the same automation must
    end up NULL, not left at 0076's stale one-time copy — the pathological
    ">1 trigger step" case the migration's tie-break claims to handle),
    automation_steps.delivery_conversation_id is backfilled from
    automations.delivery_conversation_id onto the delivery step, both
    automations-level columns are dropped — and downgrade copies both back
    (logging a warning for any non-owning step's value it cannot map back)."""
    import logging
    from datetime import UTC, datetime

    # Land on the schema exactly as it existed before 0078 (0076 already ran,
    # so automation_steps.next_run_at exists and was backfilled once).
    db = migrated_db("0077")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        trigger_block_id = uuid.uuid4()
        delivery_block_id = uuid.uuid4()
        stale_next_run = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        fresh_next_run = datetime(2026, 9, 15, 9, 0, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_blocks (id, kind, subtype, display_name) "
                    "VALUES (:id, 'trigger', 'scheduled', 'Scheduled Trigger')"
                ),
                {"id": str(trigger_block_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_blocks (id, kind, subtype, display_name) "
                    "VALUES (:id, 'delivery', 'chat', 'Chat Delivery')"
                ),
                {"id": str(delivery_block_id)},
            )
            automation_id = _insert_role_user_and_automation(conn)

            user_id = conn.execute(
                sqlalchemy.text("SELECT user_id FROM automations WHERE id = :id"),
                {"id": str(automation_id)},
            ).scalar_one()
            delivery_conv_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text("INSERT INTO conversations (id, user_id) VALUES (:id, :u)"),
                {"id": str(delivery_conv_id), "u": str(user_id)},
            )

            trigger_step_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_steps "
                    "(id, automation_id, block_id, role, position, next_run_at) "
                    "VALUES (:id, :a, :b, 'trigger', 0, :stale)"
                ),
                {
                    "id": str(trigger_step_id),
                    "a": str(automation_id),
                    "b": str(trigger_block_id),
                    "stale": stale_next_run,
                },
            )
            # A SECOND trigger step (higher position) on the same automation —
            # the pathological ">1 trigger step" case. Migration 0076's own
            # backfill (unconditional over ALL trigger rows, no tie-break) sets
            # this to the SAME stale value as the lowest-position step above;
            # 0078 must NOT leave it at that stale value (it would be
            # immediately due under the new step-grain claim query) — it must
            # be NULLed out, since only the lowest-position step is authoritative.
            extra_trigger_step_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_steps "
                    "(id, automation_id, block_id, role, position, next_run_at) "
                    "VALUES (:id, :a, :b, 'trigger', 2, :stale)"
                ),
                {
                    "id": str(extra_trigger_step_id),
                    "a": str(automation_id),
                    "b": str(trigger_block_id),
                    "stale": stale_next_run,
                },
            )
            delivery_step_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_steps (id, automation_id, block_id, role, position) "
                    "VALUES (:id, :a, :b, 'delivery', 1)"
                ),
                {
                    "id": str(delivery_step_id),
                    "a": str(automation_id),
                    "b": str(delivery_block_id),
                },
            )

            # Simulate drift since 0076's one-time backfill: a PATCH/resume
            # after 0076 updated automations.next_run_at without touching the
            # (at-the-time-unread) step column — the step still carries the
            # STALE value from 0076's original backfill.
            conn.execute(
                sqlalchemy.text(
                    "UPDATE automations SET next_run_at = :fresh, "
                    "delivery_conversation_id = :conv WHERE id = :id"
                ),
                {"fresh": fresh_next_run, "conv": str(delivery_conv_id), "id": str(automation_id)},
            )

        # --- upgrade to 0078: re-backfill + drop + downgrade round-trip -----
        command.upgrade(db.cfg, "0078")
        with engine.begin() as conn:
            trigger_step_row = conn.execute(
                sqlalchemy.text("SELECT next_run_at FROM automation_steps WHERE id = :id"),
                {"id": str(trigger_step_id)},
            ).one()
            assert trigger_step_row.next_run_at == fresh_next_run, (
                "the trigger step's next_run_at must be RE-backfilled from the live "
                "automations.next_run_at, not left at 0076's stale one-time copy"
            )

            extra_trigger_step_row = conn.execute(
                sqlalchemy.text("SELECT next_run_at FROM automation_steps WHERE id = :id"),
                {"id": str(extra_trigger_step_id)},
            ).one()
            assert extra_trigger_step_row.next_run_at is None, (
                "a SECOND trigger step on the same automation must be NULLed out "
                "by the backfill — not left at 0076's stale value (which the new "
                "step-grain claim query would pick up as immediately due)"
            )

            delivery_step_row = conn.execute(
                sqlalchemy.text(
                    "SELECT delivery_conversation_id FROM automation_steps WHERE id = :id"
                ),
                {"id": str(delivery_step_id)},
            ).one()
            assert str(delivery_step_row.delivery_conversation_id) == str(delivery_conv_id)

            # automations.next_run_at / delivery_conversation_id no longer exist.
            cols = {
                row[0]
                for row in conn.execute(
                    sqlalchemy.text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'automations'"
                    )
                )
            }
            assert "next_run_at" not in cols
            assert "delivery_conversation_id" not in cols

        # Simulate the extra trigger step being live-scheduled while on the
        # 0078 schema (unreachable via the API today, but not DB-prevented) —
        # a non-owning step holding a value that downgrade cannot map back to
        # the single automations-level column, exercising the orphan warning.
        live_extra_next_run = datetime(2026, 10, 1, 0, 0, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("UPDATE automation_steps SET next_run_at = :v WHERE id = :id"),
                {"v": live_extra_next_run, "id": str(extra_trigger_step_id)},
            )

        # --- downgrade: both columns restored, copied back from the steps ---
        # Collect the migration logger's records with a plain handler on the logger
        # itself (independent of root/propagation).
        captured_records: list[logging.LogRecord] = []

        class _CollectHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured_records.append(record)

        migration_logger = logging.getLogger("alembic.runtime.migration")
        collect_handler = _CollectHandler()
        migration_logger.addHandler(collect_handler)
        try:
            command.downgrade(db.cfg, "0077")
        finally:
            migration_logger.removeHandler(collect_handler)
        with engine.begin() as conn:
            automation_row = conn.execute(
                sqlalchemy.text(
                    "SELECT next_run_at, delivery_conversation_id FROM automations WHERE id = :id"
                ),
                {"id": str(automation_id)},
            ).one()
            assert automation_row.next_run_at == fresh_next_run, (
                "the non-owning extra trigger step's value must NOT overwrite the "
                "owning (lowest-position) step's value copied back to automations"
            )
            assert str(automation_row.delivery_conversation_id) == str(delivery_conv_id)

        warnings = [r.getMessage() for r in captured_records if r.levelno == logging.WARNING]
        assert any("next_run_at" in msg and "1" in msg for msg in warnings), (
            "downgrade must WARN (not silently drop) when a non-owning trigger "
            f"step's value cannot be mapped back to automations.next_run_at; got: {warnings}"
        )

        # --- re-upgrade: clean round-trip ------------------------------------
        command.upgrade(db.cfg, "0078")
        with engine.begin() as conn:
            trigger_step_row = conn.execute(
                sqlalchemy.text("SELECT next_run_at FROM automation_steps WHERE id = :id"),
                {"id": str(trigger_step_id)},
            ).one()
            assert trigger_step_row.next_run_at == fresh_next_run
    finally:
        engine.dispose()


def test_automation_edges_backfill_migration_creates_ordered_chain(migrated_db):
    """Migration 0079: an existing linear automation from before step ids (trigger,
    condition, action, delivery — no edges) is backfilled to mirror EXACTLY
    what the OLD linear runner executes: trigger -> action -> delivery. The
    condition step gets ZERO edges — the runner's ``work_steps`` filter is
    ACTION/DELIVERY only (see runner.py's commented-out
    ``# condition_steps = ...`` line), so a condition step is never chained
    as an interior node, only ever a same-automation bystander."""

    db = migrated_db("0078")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        trigger_block_id = uuid.uuid4()
        condition_block_id = uuid.uuid4()
        action_block_id = uuid.uuid4()
        delivery_block_id = uuid.uuid4()
        with engine.begin() as conn:
            _insert_automation_block_full(
                conn, trigger_block_id, kind="trigger", subtype="scheduled"
            )
            _insert_automation_block_full(
                conn, condition_block_id, kind="condition", subtype="expression"
            )
            _insert_automation_block_full(conn, action_block_id, kind="action", subtype="ai_step")
            _insert_automation_block_full(conn, delivery_block_id, kind="delivery", subtype="chat")

            automation_id = _insert_role_user_and_automation(conn)
            trigger_step_id = _insert_automation_step_full(
                conn, automation_id, trigger_block_id, role="trigger", position=0
            )
            condition_step_id = _insert_automation_step_full(
                conn, automation_id, condition_block_id, role="condition", position=0
            )
            action_step_id = _insert_automation_step_full(
                conn, automation_id, action_block_id, role="action", position=0
            )
            delivery_step_id = _insert_automation_step_full(
                conn, automation_id, delivery_block_id, role="delivery", position=1
            )

        # --- upgrade to 0079: backfill happens ----------------------------------
        command.upgrade(db.cfg, "0079")
        with engine.begin() as conn:
            rows = conn.execute(
                sqlalchemy.text(
                    "SELECT from_step_id, to_step_id, outcome_key FROM automation_edges "
                    "WHERE automation_id = :a"
                ),
                {"a": str(automation_id)},
            ).all()

        pairs = {(str(r.from_step_id), str(r.to_step_id)) for r in rows}
        assert pairs == {
            (str(trigger_step_id), str(action_step_id)),
            (str(action_step_id), str(delivery_step_id)),
        }, f"expected trigger->action->delivery chain (condition unchained), got {pairs}"
        assert all(r.outcome_key is None for r in rows), (
            "no branching exists yet — every backfilled edge must be plain"
        )
        assert not any(
            str(condition_step_id) in (str(r.from_step_id), str(r.to_step_id)) for r in rows
        ), "the condition step must get ZERO edges — the runner never executes it"
    finally:
        engine.dispose()


def test_automation_edges_backfill_migration_interleaved_positions_mirrors_runner(migrated_db):
    """Migration 0079: action/delivery steps at interleaved positions
    (A0, D1, A2, D3) must backfill in POSITION order alone — A0->D1->A2->D3
    — exactly what runner.py's ``work_steps = sorted(..., key=lambda s:
    s.position)`` executes, NOT grouped by role (which would wrongly produce
    A0->A2->D1->D3)."""

    db = migrated_db("0078")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        trigger_block_id = uuid.uuid4()
        action_block_id = uuid.uuid4()
        delivery_block_id = uuid.uuid4()
        with engine.begin() as conn:
            _insert_automation_block_full(
                conn, trigger_block_id, kind="trigger", subtype="scheduled"
            )
            _insert_automation_block_full(conn, action_block_id, kind="action", subtype="ai_step")
            _insert_automation_block_full(conn, delivery_block_id, kind="delivery", subtype="chat")

            automation_id = _insert_role_user_and_automation(conn)
            trigger_step_id = _insert_automation_step_full(
                conn, automation_id, trigger_block_id, role="trigger", position=0
            )
            a0 = _insert_automation_step_full(
                conn, automation_id, action_block_id, role="action", position=0
            )
            d1 = _insert_automation_step_full(
                conn, automation_id, delivery_block_id, role="delivery", position=1
            )
            a2 = _insert_automation_step_full(
                conn, automation_id, action_block_id, role="action", position=2
            )
            d3 = _insert_automation_step_full(
                conn, automation_id, delivery_block_id, role="delivery", position=3
            )

        command.upgrade(db.cfg, "0079")
        with engine.begin() as conn:
            rows = conn.execute(
                sqlalchemy.text(
                    "SELECT from_step_id, to_step_id FROM automation_edges WHERE automation_id = :a"
                ),
                {"a": str(automation_id)},
            ).all()

        pairs = {(str(r.from_step_id), str(r.to_step_id)) for r in rows}
        assert pairs == {
            (str(trigger_step_id), str(a0)),
            (str(a0), str(d1)),
            (str(d1), str(a2)),
            (str(a2), str(d3)),
        }, (
            "must chain by position ALONE (T->A0->D1->A2->D3), mirroring the "
            f"runner, not grouped by role (T->A0->A2->D1->D3); got {pairs}"
        )
    finally:
        engine.dispose()


def test_automation_edges_backfill_migration_two_triggers_only_lowest_position_roots(migrated_db):
    """Migration 0079: an automation with TWO trigger steps must root the
    chain on the lowest-position trigger only — the second trigger is its
    own independent root and gets ZERO edges, never chained as
    an interior node (T0 -> T1 -> A -> D would be wrong)."""

    db = migrated_db("0078")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        trigger_block_id = uuid.uuid4()
        action_block_id = uuid.uuid4()
        delivery_block_id = uuid.uuid4()
        with engine.begin() as conn:
            _insert_automation_block_full(
                conn, trigger_block_id, kind="trigger", subtype="scheduled"
            )
            _insert_automation_block_full(conn, action_block_id, kind="action", subtype="ai_step")
            _insert_automation_block_full(conn, delivery_block_id, kind="delivery", subtype="chat")

            automation_id = _insert_role_user_and_automation(conn)
            # Second trigger inserted FIRST with a HIGHER position, so a
            # naive "first row wins" implementation would get this wrong —
            # the true root must be picked by position, not insertion order.
            trigger_b_id = _insert_automation_step_full(
                conn, automation_id, trigger_block_id, role="trigger", position=5
            )
            trigger_a_id = _insert_automation_step_full(
                conn, automation_id, trigger_block_id, role="trigger", position=0
            )
            action_id = _insert_automation_step_full(
                conn, automation_id, action_block_id, role="action", position=0
            )
            delivery_id = _insert_automation_step_full(
                conn, automation_id, delivery_block_id, role="delivery", position=1
            )

        command.upgrade(db.cfg, "0079")
        with engine.begin() as conn:
            rows = conn.execute(
                sqlalchemy.text(
                    "SELECT from_step_id, to_step_id FROM automation_edges WHERE automation_id = :a"
                ),
                {"a": str(automation_id)},
            ).all()

        pairs = {(str(r.from_step_id), str(r.to_step_id)) for r in rows}
        assert pairs == {
            (str(trigger_a_id), str(action_id)),
            (str(action_id), str(delivery_id)),
        }, f"expected lowest-position trigger to root the chain alone, got {pairs}"
        assert not any(
            str(trigger_b_id) in (str(r.from_step_id), str(r.to_step_id)) for r in rows
        ), "the non-root (higher-position) trigger must get ZERO edges"
    finally:
        engine.dispose()


def test_automation_edges_backfill_migration_idempotent_and_skips_existing(migrated_db):
    """Migration 0079: (a) an automation that already has an edge is left
    alone — not duplicated; (b) invoking the backfill logic a SECOND time
    (bypassing alembic's revision bookkeeping, which would no-op a repeat
    ``command.upgrade`` to an already-applied revision without proving
    anything about the migration body itself) creates no further edges."""
    import importlib

    db = migrated_db("0078")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        trigger_block_id = uuid.uuid4()
        action_block_id = uuid.uuid4()
        delivery_block_id = uuid.uuid4()
        with engine.begin() as conn:
            _insert_automation_block_full(
                conn, trigger_block_id, kind="trigger", subtype="scheduled"
            )
            _insert_automation_block_full(conn, action_block_id, kind="action", subtype="ai_step")
            _insert_automation_block_full(conn, delivery_block_id, kind="delivery", subtype="chat")

            # Automation A: linear, no edges yet — must get backfilled.
            automation_a = _insert_role_user_and_automation(conn)
            _insert_automation_step_full(
                conn, automation_a, trigger_block_id, role="trigger", position=0
            )
            _insert_automation_step_full(
                conn, automation_a, action_block_id, role="action", position=0
            )
            _insert_automation_step_full(
                conn, automation_a, delivery_block_id, role="delivery", position=1
            )

            # Automation B: already has a (pre-existing) edge — must be skipped
            # entirely, not have a second edge added alongside it.
            automation_b = _insert_role_user_and_automation(conn)
            b_trigger = _insert_automation_step_full(
                conn, automation_b, trigger_block_id, role="trigger", position=0
            )
            b_action = _insert_automation_step_full(
                conn, automation_b, action_block_id, role="action", position=0
            )
            pre_existing_edge_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_edges (id, automation_id, from_step_id, to_step_id, "
                    "outcome_key) VALUES (:id, :a, :f, :t, NULL)"
                ),
                {
                    "id": str(pre_existing_edge_id),
                    "a": str(automation_b),
                    "f": str(b_trigger),
                    "t": str(b_action),
                },
            )

        # --- upgrade to 0079 -----------------------------------------------------
        command.upgrade(db.cfg, "0079")

        with engine.begin() as conn:
            a_edges = conn.execute(
                sqlalchemy.text("SELECT id FROM automation_edges WHERE automation_id = :a"),
                {"a": str(automation_a)},
            ).all()
            assert len(a_edges) == 2

            b_edges = conn.execute(
                sqlalchemy.text("SELECT id FROM automation_edges WHERE automation_id = :a"),
                {"a": str(automation_b)},
            ).all()
            assert len(b_edges) == 1
            assert str(b_edges[0].id) == str(pre_existing_edge_id), (
                "an automation with a pre-existing edge must be skipped, not "
                "have a duplicate edge added"
            )

        # --- call the migration body directly a SECOND time, on the SAME
        #     (now fully-backfilled) data, to prove idempotency at the SQL
        #     level, not just "alembic won't rerun an applied revision".
        mig = importlib.import_module(
            "backend.db.migrations.versions.0079_backfill_automation_edges"
        )
        with engine.begin() as conn:
            backfilled, skipped, degenerate = mig._backfill_edges(conn)
            assert backfilled == 0, "a second run must backfill nothing further"
            assert skipped == 2, "both automations now have edges and must be skipped"
            assert degenerate == 0

            a_edge_count_after = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_edges WHERE automation_id = :a"),
                {"a": str(automation_a)},
            ).scalar_one()
            assert a_edge_count_after == 2, "no duplicate edges after a second backfill run"
    finally:
        engine.dispose()


def test_automation_edges_backfill_migration_handles_degenerate_trigger_only_automation(
    migrated_db,
):
    """A single-step (trigger-only) automation has nothing to chain — the
    migration must not crash and must create zero edges for it, while a
    normal 3-step automation in the same run still gets its full chain."""

    db = migrated_db("0078")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        trigger_block_id = uuid.uuid4()
        action_block_id = uuid.uuid4()
        delivery_block_id = uuid.uuid4()
        with engine.begin() as conn:
            _insert_automation_block_full(
                conn, trigger_block_id, kind="trigger", subtype="scheduled"
            )
            _insert_automation_block_full(conn, action_block_id, kind="action", subtype="ai_step")
            _insert_automation_block_full(conn, delivery_block_id, kind="delivery", subtype="chat")

            # Degenerate: trigger-only automation (e.g. a webhook trigger whose
            # composer flow was interrupted before the action/delivery steps
            # were written — nothing to chain).
            degenerate_automation = _insert_role_user_and_automation(conn)
            _insert_automation_step_full(
                conn, degenerate_automation, trigger_block_id, role="trigger", position=0
            )

            # Control: a normal automation in the same migration run.
            normal_automation = _insert_role_user_and_automation(conn)
            _insert_automation_step_full(
                conn, normal_automation, trigger_block_id, role="trigger", position=0
            )
            _insert_automation_step_full(
                conn, normal_automation, action_block_id, role="action", position=0
            )
            _insert_automation_step_full(
                conn, normal_automation, delivery_block_id, role="delivery", position=1
            )

        # Must not raise.
        command.upgrade(db.cfg, "0079")

        with engine.begin() as conn:
            degenerate_edge_count = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_edges WHERE automation_id = :a"),
                {"a": str(degenerate_automation)},
            ).scalar_one()
            assert degenerate_edge_count == 0

            normal_edge_count = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_edges WHERE automation_id = :a"),
                {"a": str(normal_automation)},
            ).scalar_one()
            assert normal_edge_count == 2
    finally:
        engine.dispose()


def test_automation_edges_backfill_migration_up_down_up_clean(migrated_db):
    """Reversibility: downgrade removes exactly the sentinel-stamped edges
    this migration created — a pre-existing edge belonging to a DIFFERENT
    automation (simulating one written by ``create_automation`` with a real
    ``now()`` timestamp) is left untouched — and re-upgrading recreates the
    backfilled chain identically."""

    db = migrated_db("0078")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        trigger_block_id = uuid.uuid4()
        action_block_id = uuid.uuid4()
        delivery_block_id = uuid.uuid4()
        with engine.begin() as conn:
            _insert_automation_block_full(
                conn, trigger_block_id, kind="trigger", subtype="scheduled"
            )
            _insert_automation_block_full(conn, action_block_id, kind="action", subtype="ai_step")
            _insert_automation_block_full(conn, delivery_block_id, kind="delivery", subtype="chat")

            automation_id = _insert_role_user_and_automation(conn)
            _insert_automation_step_full(
                conn, automation_id, trigger_block_id, role="trigger", position=0
            )
            _insert_automation_step_full(
                conn, automation_id, action_block_id, role="action", position=0
            )
            _insert_automation_step_full(
                conn, automation_id, delivery_block_id, role="delivery", position=1
            )

            # A second automation whose edge is written with a real (non-
            # sentinel) created_at — standing in for a create_automation-
            # authored edge minted after this migration deploys. Downgrade
            # must never touch it.
            other_automation = _insert_role_user_and_automation(conn)
            other_trigger = _insert_automation_step_full(
                conn, other_automation, trigger_block_id, role="trigger", position=0
            )
            other_action = _insert_automation_step_full(
                conn, other_automation, action_block_id, role="action", position=0
            )
            real_edge_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_edges (id, automation_id, from_step_id, to_step_id, "
                    "outcome_key, created_at) VALUES (:id, :a, :f, :t, NULL, now())"
                ),
                {
                    "id": str(real_edge_id),
                    "a": str(other_automation),
                    "f": str(other_trigger),
                    "t": str(other_action),
                },
            )

        # --- up ---------------------------------------------------------------
        command.upgrade(db.cfg, "0079")
        with engine.begin() as conn:
            count_after_up1 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_edges WHERE automation_id = :a"),
                {"a": str(automation_id)},
            ).scalar_one()
        assert count_after_up1 == 2

        # --- down ---------------------------------------------------------------
        command.downgrade(db.cfg, "0078")
        with engine.begin() as conn:
            count_after_down = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_edges WHERE automation_id = :a"),
                {"a": str(automation_id)},
            ).scalar_one()
            assert count_after_down == 0, "downgrade must remove the backfilled edges"

            other_edge_row = conn.execute(
                sqlalchemy.text("SELECT id FROM automation_edges WHERE automation_id = :a"),
                {"a": str(other_automation)},
            ).one()
            assert str(other_edge_row.id) == str(real_edge_id), (
                "downgrade must never remove an edge it did not create "
                "(identified by the sentinel created_at, not by automation)"
            )

        # --- up again -------------------------------------------------------------
        command.upgrade(db.cfg, "0079")
        with engine.begin() as conn:
            count_after_up2 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM automation_edges WHERE automation_id = :a"),
                {"a": str(automation_id)},
            ).scalar_one()
        assert count_after_up2 == 2, "re-upgrading must recreate the same chain"
    finally:
        engine.dispose()


def test_skill_tools_table_schema_and_nullability(db_engine):
    """Table exists with the right columns; skill_id/mcp_server_id/mcp_tool/
    created_at are NOT NULL, mutating is nullable (the
    per-declared-tool admin override, moved off skills.mutating by migration
    0083). ``skills.expects`` is nullable and defaults to NULL.
    ``skills.owner_user_id`` (0093) was dropped by 0108 and is
    back since 0139 with ``owner_persona_id``, both nullable.
    skills no longer has mcp_server_id/mcp_tool/mutating at all."""
    inspector = sqlalchemy.inspect(db_engine)

    st_columns = {c["name"]: c for c in inspector.get_columns("skill_tools")}
    assert set(st_columns) == {
        "id",
        "skill_id",
        "mcp_server_id",
        "mcp_tool",
        "mutating",
        "created_at",
    }
    assert st_columns["skill_id"]["nullable"] is False
    assert st_columns["mcp_server_id"]["nullable"] is False
    assert st_columns["mcp_tool"]["nullable"] is False
    assert st_columns["mutating"]["nullable"] is True
    assert st_columns["created_at"]["nullable"] is False

    skills_columns = {c["name"]: c for c in inspector.get_columns("skills")}
    assert "expects" in skills_columns
    assert skills_columns["expects"]["nullable"] is True
    for gone in ("group_id", "role_grant_opt_in"):
        assert gone not in skills_columns, gone
    assert skills_columns["owner_user_id"]["nullable"] is True
    assert skills_columns["owner_persona_id"]["nullable"] is True
    assert "mcp_server_id" not in skills_columns
    assert "mcp_tool" not in skills_columns
    assert "mutating" not in skills_columns

    with db_engine.begin() as conn:
        skill_id, _, _ = _insert_full_skill_stack(conn)
        row = conn.execute(
            sqlalchemy.text("SELECT expects FROM skills WHERE id = :id"),
            {"id": str(skill_id)},
        ).one()
        assert row.expects is None


def test_skill_tools_expects_is_free_text(db_engine):
    """expects has no validation this change — any text is accepted."""
    with db_engine.begin() as conn:
        skill_id, _, _ = _insert_full_skill_stack(conn)
        conn.execute(
            sqlalchemy.text("UPDATE skills SET expects = :e WHERE id = :id"),
            {"e": "a file", "id": str(skill_id)},
        )
        value = conn.execute(
            sqlalchemy.text("SELECT expects FROM skills WHERE id = :id"), {"id": str(skill_id)}
        ).scalar_one()
        assert value == "a file"


def test_skill_tools_unique_rejects_duplicate_on_same_skill_but_allows_across_skills(db_engine):
    """UNIQUE (skill_id, mcp_server_id, mcp_tool): a second declaration of the
    SAME (server, tool) on the SAME skill is rejected. The identical (server,
    tool) pair declared on a DIFFERENT skill is legal — the constraint is
    per-skill, not global (e.g. two skills in different groups both
    declaring the same read-only lookup tool)."""
    # First transaction commits the setup — _insert_full_skill_stack already
    # writes the one legal (server_id, "get_balance") skill_tools row for
    # skill_id, so it survives into later transactions (a Postgres
    # IntegrityError aborts the WHOLE enclosing transaction, not just the
    # failing statement — the duplicate attempt below must therefore run in
    # its own transaction, separate from the setup it depends on, or the
    # setup rows would be rolled back too).
    with db_engine.begin() as conn:
        skill_id, group_id, server_id = _insert_full_skill_stack(conn)

    # Second transaction: the duplicate attempt. This whole transaction rolls
    # back on the IntegrityError — fine, it has nothing else to preserve.
    with db_engine.begin() as conn:
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _insert_skill_tool(
                conn, skill_id=skill_id, mcp_server_id=server_id, mcp_tool="get_balance"
            )

    # Third transaction — the setup from the first transaction is intact.
    with db_engine.begin() as conn:
        other_skill_id = _insert_skill_head(conn, group_id=group_id)
        # Same (server_id, tool) as the first skill's declared row, but a
        # DIFFERENT skill_id — must succeed.
        _insert_skill_tool(
            conn, skill_id=other_skill_id, mcp_server_id=server_id, mcp_tool="get_balance"
        )
        count = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM skill_tools WHERE mcp_server_id = :s"),
            {"s": str(server_id)},
        ).scalar_one()
        assert count == 2


def test_skill_tools_cascade_delete_on_skill(db_engine):
    """Deleting a skill removes its declared skill_tools rows."""
    with db_engine.begin() as conn:
        skill_id, _, server_id = _insert_full_skill_stack(conn)
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO skill_tools (id, skill_id, mcp_server_id, mcp_tool) "
                "VALUES (:id, :skill_id, :server_id, 'tool_a')"
            ),
            {"id": str(uuid.uuid4()), "skill_id": str(skill_id), "server_id": str(server_id)},
        )

        conn.execute(sqlalchemy.text("DELETE FROM skills WHERE id = :id"), {"id": str(skill_id)})

        remaining = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM skill_tools WHERE skill_id = :id"),
            {"id": str(skill_id)},
        ).scalar_one()
        assert remaining == 0


def test_skill_tools_mcp_server_restrict_on_delete_even_for_a_non_primary_server(db_engine):
    """ON DELETE RESTRICT on skill_tools.mcp_server_id mirrors the posture on
    skills.mcp_server_id. Proven against a server that is NOT the skill's own
    primary mcp_server_id — only referenced via the join table — because the
    server binds per declared tool, not per skill (a skill's declared tools
    may span servers other than its own single-tool mcp_server_id)."""
    with db_engine.begin() as conn:
        skill_id, _, primary_server_id = _insert_full_skill_stack(conn)
        other_server_id = _insert_mcp_server(conn)
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO skill_tools (id, skill_id, mcp_server_id, mcp_tool) "
                "VALUES (:id, :skill_id, :server_id, 'other_tool')"
            ),
            {
                "id": str(uuid.uuid4()),
                "skill_id": str(skill_id),
                "server_id": str(other_server_id),
            },
        )
        assert other_server_id != primary_server_id

        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text("DELETE FROM mcp_servers WHERE id = :id"),
                {"id": str(other_server_id)},
            )
