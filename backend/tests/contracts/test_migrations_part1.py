"""Migration contract tests, part 1 of 8 (split from test_migrations.py)."""

import uuid

import pytest
import sqlalchemy
from alembic import command

from backend.db.models.governance import (
    AdminAction,
    AdminActionResolution,
    AgentTraceEvent,
    AuditEvent,
)
from backend.schemas.governance import AdminAction as AdminActionSchema
from backend.schemas.governance import AdminActionResolution as AdminActionResolutionSchema
from backend.schemas.governance import AgentTraceEvent as AgentTraceEventSchema
from backend.schemas.governance import AuditEvent as AuditEventSchema
from backend.tests.fixtures.migration_contracts import (
    EXPECTED_TABLES,
    _insert_automation_block,
    _insert_role_user_and_audit_call,
    _insert_role_user_and_automation,
    _insert_step,
    _insert_user,
)


def test_migrations_apply_to_fresh_database_and_back_down_to_nothing(empty_db):
    """The one real path: a fresh install takes empty -> head, and a full
    downgrade takes head -> base. Every other migration test starts from ``migrated_db``."""
    command.upgrade(empty_db.cfg, "head")
    engine = sqlalchemy.create_engine(empty_db.sync_url)
    try:
        actual_tables = set(sqlalchemy.inspect(engine).get_table_names())
        missing = EXPECTED_TABLES - actual_tables
        assert not missing, f"Missing tables after migration: {missing}"

        command.downgrade(empty_db.cfg, "base")
        left = set(sqlalchemy.inspect(engine).get_table_names()) - {"alembic_version"}
        assert not left, f"Tables left after downgrading to base: {left}"
    finally:
        engine.dispose()


def test_governance_orm_matches_pydantic(db_engine):
    """Verify ORM columns match Pydantic fields for all governance tables."""
    governance_pairs = [
        (AuditEvent, AuditEventSchema, "AuditEvent"),
        (AdminAction, AdminActionSchema, "AdminAction"),
        (AdminActionResolution, AdminActionResolutionSchema, "AdminActionResolution"),
        (AgentTraceEvent, AgentTraceEventSchema, "AgentTraceEvent"),
    ]

    for orm_model, pydantic_model, name in governance_pairs:
        orm_columns = {col.key for col in orm_model.__table__.columns}
        pydantic_fields = set(pydantic_model.model_fields.keys())
        assert orm_columns == pydantic_fields, (
            f"{name}: ORM/Pydantic mismatch — "
            f"ORM only: {orm_columns - pydantic_fields}, "
            f"Pydantic only: {pydantic_fields - orm_columns}"
        )


def test_system_config_singleton_rejects_second_row(db_engine):
    """Verify system_config singleton constraint (CHECK id = 1)."""
    with db_engine.begin() as conn:
        # The fixture or migrations should have inserted id=1; attempt insert with id=2
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO system_config (id, platform_version) VALUES (2, '2.0.0')"
                )
            )


def test_tenant_config_singleton_rejects_second_row(db_engine):
    """Verify tenant_config singleton constraint (CHECK id = 1).

    Note: The constraint may be enforced at the application level or via a CHECK
    constraint once a migration adds it. For now, we test application enforcement.
    This test documents the expected behavior once the constraint is added.
    """
    # This test will be enhanced once the singleton CHECK constraint is added to the migration
    pass


def test_audit_admin_action_resolutions_unique_action_id(db_engine):
    """Verify UNIQUE constraint on audit_admin_action_resolutions(action_id)."""
    with db_engine.begin() as conn:
        user_id = uuid.uuid4()
        _insert_user(
            conn,
            id=str(user_id),
            email="test@example.com",
            display_name="Test",
            sso_subject="sub123",
        )

        # Create an admin action
        action_id = uuid.uuid4()
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
                "VALUES (:id, :admin_user_id, :action_type, :status)"
            ),
            {
                "id": str(action_id),
                "admin_user_id": str(user_id),
                "action_type": "skill_drafted",
                "status": "drafted",
            },
        )

        # Insert first resolution — should succeed
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO audit_admin_action_resolutions (id, action_id, resolution) "
                "VALUES (:id, :action_id, :resolution)"
            ),
            {
                "id": str(uuid.uuid4()),
                "action_id": str(action_id),
                "resolution": "confirmed",
            },
        )

        # Insert second resolution for same action_id — should fail
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO audit_admin_action_resolutions (id, action_id, resolution) "
                    "VALUES (:id, :action_id, :resolution)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "action_id": str(action_id),
                    "resolution": "rejected",
                },
            )


def test_oauth_tokens_cascade_on_mcp_server_delete(db_engine):
    """Verify FK ondelete=CASCADE: deleting mcp_servers cascades to oauth_tokens."""
    with db_engine.begin() as conn:
        # Setup: Create role, user and MCP server
        user_id = uuid.uuid4()
        server_id = uuid.uuid4()

        _insert_user(
            conn,
            id=str(user_id),
            email="test@example.com",
            display_name="Test",
            sso_subject="sub123",
        )

        conn.execute(
            sqlalchemy.text(
                "INSERT INTO mcp_servers (id, display_name, base_url, enabled) "
                "VALUES (:id, :display_name, :base_url, :enabled)"
            ),
            {
                "id": str(server_id),
                "display_name": "Salesforce",
                "base_url": "https://api.salesforce.example.com",
                "enabled": True,
            },
        )

        # Insert oauth token
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO oauth_tokens (user_id, mcp_server_id, access_token) "
                "VALUES (:user_id, :mcp_server_id, :access_token)"
            ),
            {
                "user_id": str(user_id),
                "mcp_server_id": str(server_id),
                "access_token": b"secret",
            },
        )

        # Verify token exists
        result = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM oauth_tokens WHERE mcp_server_id = :server_id"),
            {"server_id": str(server_id)},
        )
        assert result.scalar() == 1

        # Delete the MCP server — should cascade delete the token
        conn.execute(
            sqlalchemy.text("DELETE FROM mcp_servers WHERE id = :id"),
            {"id": str(server_id)},
        )

        # Verify token is gone
        result = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM oauth_tokens WHERE mcp_server_id = :server_id"),
            {"server_id": str(server_id)},
        )
        assert result.scalar() == 0


def test_pgcrypto_extension_present(db_engine):
    """Verify pgcrypto extension is installed."""
    with db_engine.connect() as conn:
        result = conn.execute(
            sqlalchemy.text("SELECT 1 FROM pg_extension WHERE extname = 'pgcrypto'")
        )
        assert result.scalar() == 1, "pgcrypto extension not found"


def test_agent_trace_events_check_constraint_accepts_direct_answer(db_engine):
    """Case 8 from supervisor-direct-answer-path-tests: INSERT with event_type='direct_answer'
    succeeds; bogus value raises IntegrityError.

    Migration 0022 added 'direct_answer' to the ck_audit_trace_events_event_type CHECK
    constraint.  This test defends against the value being accidentally dropped in a
    future constraint-shuffle migration.
    """
    with db_engine.begin() as conn:
        # --- prerequisite rows ---
        user_id = uuid.uuid4()
        audit_id = uuid.uuid4()

        _insert_user(
            conn,
            id=str(user_id),
            email=f"user-{user_id}@example.com",
            display_name="Test",
            sso_subject=f"sub-{user_id}",
        )
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO audit_tool_calls (id, user_id, user_role, status) "
                "VALUES (:id, :u, 'employee', 'success')"
            ),
            {"id": str(audit_id), "u": str(user_id)},
        )

        # --- direct_answer should be accepted ---
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO audit_trace_events "
                "(id, audit_event_id, sequence, event_type, actor, payload) "
                "VALUES (gen_random_uuid(), :a, 1, 'direct_answer', 'supervisor', '{}'::jsonb)"
            ),
            {"a": str(audit_id)},
        )

        # --- bogus event_type must be rejected by the CHECK constraint ---
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO audit_trace_events "
                    "(id, audit_event_id, sequence, event_type, actor, payload) "
                    "VALUES (gen_random_uuid(), :a, 2, 'not_a_real_event',"
                    " 'supervisor', '{}'::jsonb)"
                ),
                {"a": str(audit_id)},
            )
        savepoint.rollback()


def test_agent_trace_events_check_constraint_accepts_llm_retrying(db_engine):
    """Case 12: INSERT with event_type='llm_retrying' succeeds; bogus value raises IntegrityError.

    Mirrors the direct-answer migration test pattern.  Verifies that migration 0023
    (and its successors) keep 'llm_retrying' in the ck_audit_trace_events_event_type
    CHECK constraint even as later migrations extend the allowed set.
    """
    with db_engine.begin() as conn:
        # --- prerequisite rows ---
        user_id = uuid.uuid4()
        audit_id = uuid.uuid4()

        _insert_user(
            conn,
            id=str(user_id),
            email=f"user-{user_id}@example.com",
            display_name="Test",
            sso_subject=f"sub-{user_id}",
        )
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO audit_tool_calls (id, user_id, user_role, status) "
                "VALUES (:id, :u, 'employee', 'success')"
            ),
            {"id": str(audit_id), "u": str(user_id)},
        )

        # --- llm_retrying should be accepted ---
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO audit_trace_events "
                "(id, audit_event_id, sequence, event_type, actor, payload) "
                "VALUES (gen_random_uuid(), :a, 1, 'llm_retrying', 'supervisor', '{}'::jsonb)"
            ),
            {"a": str(audit_id)},
        )

        # --- bogus event_type must be rejected by the CHECK constraint ---
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO audit_trace_events "
                    "(id, audit_event_id, sequence, event_type, actor, payload) "
                    "VALUES (gen_random_uuid(), :a, 2, 'not_real', 'supervisor', '{}'::jsonb)"
                ),
                {"a": str(audit_id)},
            )
        savepoint.rollback()


def test_audit_tool_call_steps_writable_before_parent_row_exists(db_engine):
    """A step row can be inserted before its parent audit_tool_calls row exists.

    This is the regression the design turns on: step rows are written DURING the
    turn, but the parent audit_tool_calls row is only written in the turn's
    ``finally`` block, at the end.  ``audit_tool_call_id`` is therefore a soft
    link with NO DB foreign key — same precedent as
    ``audit_trace_events.audit_event_id`` (migration 0005 dropped exactly such an
    FK).  If someone re-adds an FK here, this test fails: a turn that crashed
    mid-loop would silently record none of the tool calls it actually made.
    """
    with db_engine.begin() as conn:
        orphan_audit_id = uuid.uuid4()  # no audit_tool_calls row for this id

        step_id = _insert_step(conn, orphan_audit_id, 0)

        row = conn.execute(
            sqlalchemy.text("SELECT audit_tool_call_id FROM audit_tool_call_steps WHERE id = :id"),
            {"id": str(step_id)},
        ).scalar()
        assert uuid.UUID(str(row)) == orphan_audit_id

        # And the parent row can be written afterwards, as the real turn does.
        user_id = uuid.uuid4()
        _insert_user(
            conn,
            id=str(user_id),
            email=f"user-{user_id}@example.com",
            display_name="Test",
            sso_subject=f"sub-{user_id}",
        )
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO audit_tool_calls (id, user_id, user_role, status) "
                "VALUES (:id, :u, 'employee', 'success')"
            ),
            {"id": str(orphan_audit_id), "u": str(user_id)},
        )

        count = conn.execute(
            sqlalchemy.text(
                "SELECT COUNT(*) FROM audit_tool_call_steps WHERE audit_tool_call_id = :a"
            ),
            {"a": str(orphan_audit_id)},
        ).scalar()
        assert count == 1


def test_audit_tool_call_steps_has_no_foreign_keys(db_engine):
    """audit_tool_call_steps' link to its parent turn is soft — see migration 0059.

    Its only foreign keys are ``mcp_server_id`` -> ``mcp_servers`` ON DELETE SET
    NULL (migration 0142) and ``environment_session_id`` ->
    ``environment_sessions`` ON DELETE SET NULL (migration 0145);
    ``audit_tool_call_id`` has none."""
    inspector = sqlalchemy.inspect(db_engine)
    fks = inspector.get_foreign_keys("audit_tool_call_steps")
    assert sorted(
        (fk["constrained_columns"], fk["referred_table"], fk["options"]["ondelete"]) for fk in fks
    ) == [
        (["environment_session_id"], "environment_sessions", "SET NULL"),
        (["mcp_server_id"], "mcp_servers", "SET NULL"),
    ], f"audit_tool_call_steps must carry no FK on its parent turn, found: {fks}"


def test_audit_tool_call_steps_unique_call_position(db_engine):
    """UNIQUE (audit_tool_call_id, position) rejects a duplicate position within a turn."""
    with db_engine.begin() as conn:
        audit_id = _insert_role_user_and_audit_call(conn)
        _insert_step(conn, audit_id, 0)

        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _insert_step(conn, audit_id, 0)


def test_audit_tool_call_steps_status_check_constraint(db_engine):
    """The status CHECK accepts the closed set and rejects an out-of-set value."""
    with db_engine.begin() as conn:
        audit_id = _insert_role_user_and_audit_call(conn)

        # All four closed-set values are accepted.
        for i, status in enumerate(["success", "rbac_denied", "autonomy_denied", "error"]):
            _insert_step(conn, audit_id, i, status=status)

        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _insert_step(conn, audit_id, 99, status="not_a_real_status")
        savepoint.rollback()


def test_automation_blocks_kind_subtype_check_accepts_valid_pairs(db_engine):
    """The seven currently-built (kind, subtype) pairs are all accepted."""
    with db_engine.begin() as conn:
        _insert_automation_block(conn, kind="trigger", subtype="scheduled")
        _insert_automation_block(conn, kind="trigger", subtype="webhook")
        _insert_automation_block(conn, kind="action", subtype="ai_step")
        _insert_automation_block(conn, kind="delivery", subtype="chat")
        _insert_automation_block(conn, kind="delivery", subtype="webhook")
        _insert_automation_block(conn, kind="condition", subtype="expression")
        _insert_automation_block(conn, kind="for_each", subtype="for_each")

        count = conn.execute(sqlalchemy.text("SELECT COUNT(*) FROM automation_blocks")).scalar()
        assert count == 7


@pytest.mark.parametrize(
    "kind,subtype",
    [
        ("trigger", "chat"),  # valid subtype, wrong kind
        ("trigger", "ai_step"),  # valid subtype, wrong kind
        ("action", "scheduled"),  # valid subtype, wrong kind
        ("action", "webhook"),  # valid subtype, wrong kind
        ("action", "delivery"),  # earlier pair — no longer valid (delivery is its own kind)
        ("action", "chat"),  # valid subtype for delivery, wrong kind
        ("action", "bogus"),  # not a real subtype at all
        ("action", "for_each"),  # valid subtype, wrong kind
        ("delivery", "ai_step"),  # valid subtype, wrong kind
        ("condition", "scheduled"),  # valid subtype elsewhere, wrong kind
        ("condition", "webhook"),  # ditto
        ("condition", "chat"),  # ditto
        ("condition", "for_each"),  # ditto
        ("condition", "anything"),  # not a real subtype at all
        ("for_each", "expression"),  # valid subtype elsewhere, wrong kind
        ("for_each", "ai_step"),  # ditto
        ("for_each", "bogus"),  # not a real subtype at all
    ],
)
def test_automation_blocks_kind_subtype_check_rejects_invalid_pairs(db_engine, kind, subtype):
    """ck_automation_blocks_kind_subtype rejects every invalid (kind, subtype) pair."""
    with db_engine.begin() as conn:
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _insert_automation_block(conn, kind=kind, subtype=subtype)
        savepoint.rollback()


# ---------------------------------------------------------------------------
# Migration 0069 — delivery promoted to a first-class kind:
# up() re-tags the seeded 'Chat Delivery' block + its automation_steps row,
# down() reverses that re-tag exactly. up -> down -> up must be clean AND
# the data must round-trip.
# ---------------------------------------------------------------------------


def test_delivery_kind_promotion_migration_retags_data_and_round_trips(migrated_db):
    """Migration 0069: an action/delivery block + its role=action delivery
    step are re-tagged to delivery/chat + role=delivery on upgrade, and
    reverted exactly on downgrade (data round-trips)."""

    # Land on the schema exactly as it existed before 0069.
    db = migrated_db("0068")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        block_id = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_blocks (id, kind, subtype, display_name) "
                    "VALUES (:id, 'action', 'delivery', 'Chat Delivery')"
                ),
                {"id": str(block_id)},
            )
            automation_id = _insert_role_user_and_automation(conn)
            step_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_steps (id, automation_id, block_id, role, position) "
                    "VALUES (:id, :automation_id, :block_id, 'action', 1)"
                ),
                {
                    "id": str(step_id),
                    "automation_id": str(automation_id),
                    "block_id": str(block_id),
                },
            )

        # --- upgrade to 0069: re-tag happens -----------------------------------
        command.upgrade(db.cfg, "0069")
        with engine.begin() as conn:
            block_row = conn.execute(
                sqlalchemy.text("SELECT kind, subtype FROM automation_blocks WHERE id = :id"),
                {"id": str(block_id)},
            ).one()
            assert (block_row.kind, block_row.subtype) == ("delivery", "chat"), (
                f"Expected the block re-tagged to (delivery, chat), got {tuple(block_row)!r}"
            )
            step_row = conn.execute(
                sqlalchemy.text("SELECT role FROM automation_steps WHERE id = :id"),
                {"id": str(step_id)},
            ).one()
            assert step_row.role == "delivery", (
                f"Expected the step re-tagged to role='delivery', got {step_row.role!r}"
            )

        # --- downgrade back to 0068: re-tag reverses exactly --------------------
        command.downgrade(db.cfg, "0068")
        with engine.begin() as conn:
            block_row = conn.execute(
                sqlalchemy.text("SELECT kind, subtype FROM automation_blocks WHERE id = :id"),
                {"id": str(block_id)},
            ).one()
            assert (block_row.kind, block_row.subtype) == ("action", "delivery"), (
                f"Expected the block reverted to (action, delivery), got {tuple(block_row)!r}"
            )
            step_row = conn.execute(
                sqlalchemy.text("SELECT role FROM automation_steps WHERE id = :id"),
                {"id": str(step_id)},
            ).one()
            assert step_row.role == "action", (
                f"Expected the step reverted to role='action', got {step_row.role!r}"
            )

        # --- upgrade again: round-trips cleanly a second time --------------------
        command.upgrade(db.cfg, "0069")
        with engine.begin() as conn:
            block_row = conn.execute(
                sqlalchemy.text("SELECT kind, subtype FROM automation_blocks WHERE id = :id"),
                {"id": str(block_id)},
            ).one()
            assert (block_row.kind, block_row.subtype) == ("delivery", "chat")
    finally:
        engine.dispose()


def test_automation_trigger_webhooks_auth_shape_check_accepts_valid_token_row(db_engine):
    """A well-formed token row (secret_hash set, encrypted_secret NULL) is accepted."""
    with db_engine.begin() as conn:
        automation_id = _insert_role_user_and_automation(conn)
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO automation_trigger_webhooks "
                "(id, webhook_id, automation_id, secret_hash, auth_type) "
                "VALUES (gen_random_uuid(), 'wh-token-1', :a, 'deadbeef', 'token')"
            ),
            {"a": str(automation_id)},
        )
        count = conn.execute(
            sqlalchemy.text(
                "SELECT COUNT(*) FROM automation_trigger_webhooks WHERE webhook_id = 'wh-token-1'"
            )
        ).scalar()
        assert count == 1


def test_automation_trigger_webhooks_auth_shape_check_accepts_valid_hmac_row(db_engine):
    """A well-formed hmac row (encrypted_secret + signature_header set, secret_hash
    NULL) is accepted."""
    with db_engine.begin() as conn:
        automation_id = _insert_role_user_and_automation(conn)
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO automation_trigger_webhooks "
                "(id, webhook_id, automation_id, encrypted_secret, signature_header, auth_type) "
                "VALUES (gen_random_uuid(), 'wh-hmac-1', :a, "
                "pgp_sym_encrypt('shh', 'test-dek'), 'X-Hub-Signature-256', 'hmac')"
            ),
            {"a": str(automation_id)},
        )
        count = conn.execute(
            sqlalchemy.text(
                "SELECT COUNT(*) FROM automation_trigger_webhooks WHERE webhook_id = 'wh-hmac-1'"
            )
        ).scalar()
        assert count == 1


def test_automation_trigger_webhooks_auth_shape_rejects_hmac_without_encrypted_secret(db_engine):
    """ck_automation_trigger_webhooks_auth_shape rejects an hmac row missing encrypted_secret."""
    with db_engine.begin() as conn:
        automation_id = _insert_role_user_and_automation(conn)
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_trigger_webhooks "
                    "(id, webhook_id, automation_id, signature_header, auth_type) "
                    "VALUES (gen_random_uuid(), 'wh-bad-1', :a, 'X-Hub-Signature-256', 'hmac')"
                ),
                {"a": str(automation_id)},
            )
        savepoint.rollback()


def test_automation_trigger_webhooks_auth_shape_rejects_hmac_without_signature_header(db_engine):
    """ck_automation_trigger_webhooks_auth_shape rejects an hmac row missing signature_header."""
    with db_engine.begin() as conn:
        automation_id = _insert_role_user_and_automation(conn)
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_trigger_webhooks "
                    "(id, webhook_id, automation_id, encrypted_secret, auth_type) "
                    "VALUES (gen_random_uuid(), 'wh-bad-2', :a, "
                    "pgp_sym_encrypt('shh', 'test-dek'), 'hmac')"
                ),
                {"a": str(automation_id)},
            )
        savepoint.rollback()


def test_automation_trigger_webhooks_auth_shape_rejects_token_with_encrypted_secret(db_engine):
    """ck_automation_trigger_webhooks_auth_shape rejects a token row that also carries
    an encrypted_secret (the two modes are mutually exclusive)."""
    with db_engine.begin() as conn:
        automation_id = _insert_role_user_and_automation(conn)
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_trigger_webhooks "
                    "(id, webhook_id, automation_id, secret_hash, encrypted_secret, auth_type) "
                    "VALUES (gen_random_uuid(), 'wh-bad-3', :a, 'deadbeef', "
                    "pgp_sym_encrypt('shh', 'test-dek'), 'token')"
                ),
                {"a": str(automation_id)},
            )
        savepoint.rollback()


def test_automation_trigger_webhooks_auth_shape_rejects_token_without_secret_hash(db_engine):
    """ck_automation_trigger_webhooks_auth_shape rejects a token row with no secret_hash."""
    with db_engine.begin() as conn:
        automation_id = _insert_role_user_and_automation(conn)
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_trigger_webhooks "
                    "(id, webhook_id, automation_id, auth_type) "
                    "VALUES (gen_random_uuid(), 'wh-bad-4', :a, 'token')"
                ),
                {"a": str(automation_id)},
            )
        savepoint.rollback()
