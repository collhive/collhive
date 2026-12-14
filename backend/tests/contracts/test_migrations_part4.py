"""Migration contract tests, part 4 of 8 (split from test_migrations.py)."""

import uuid

import pytest
import sqlalchemy
from alembic import command

from backend.tests.fixtures.migration_contracts import (
    _count_persona_skill,
    _insert_automation_block_full,
    _insert_automation_instance,
    _insert_automation_instance_step,
    _insert_automation_run,
    _insert_automation_step_full,
    _insert_blueprint,
    _insert_conversation,
    _insert_conversation_persona,
    _insert_mcp_server,
    _insert_persona,
    _insert_provider_and_model,
    _insert_role_and_user,
    _insert_skill_group,
    _insert_skill_head,
    _insert_skill_tool,
)


def test_personas_migration_up_down_up_clean(migrated_db):
    """Reversibility: downgrade drops persona_skills then personas (and with
    them the backfilled rows — a one-way promotion, not a round trip; see
    the migration module docstring); skill_groups/skills are completely
    unaffected. Re-upgrading recreates both tables and re-backfills
    identically."""

    db = migrated_db("0084")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            model_id = _insert_provider_and_model(conn)
            server_id = _insert_mcp_server(conn)
            group_id = _insert_skill_group(conn, model_id, persona_name="Finance")
            skill_id = _insert_skill_head(conn, group_id=group_id)
            _insert_skill_tool(conn, skill_id=skill_id, mcp_server_id=server_id, mcp_tool="tool_a")

        # --- up ---------------------------------------------------------------
        command.upgrade(db.cfg, "0085")
        inspector = sqlalchemy.inspect(engine)
        assert "personas" in inspector.get_table_names()
        assert "persona_skills" in inspector.get_table_names()
        with engine.begin() as conn:
            personas_count_up1 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM personas")
            ).scalar_one()
        assert personas_count_up1 == 1

        # --- down ---------------------------------------------------------------
        command.downgrade(db.cfg, "0084")
        inspector = sqlalchemy.inspect(engine)
        assert "personas" not in inspector.get_table_names()
        assert "persona_skills" not in inspector.get_table_names()
        # skill_groups/skills must be completely unaffected.
        with engine.begin() as conn:
            group_row = conn.execute(
                sqlalchemy.text("SELECT persona_name FROM skill_groups WHERE id = :id"),
                {"id": str(group_id)},
            ).one()
            skill_row = conn.execute(
                sqlalchemy.text("SELECT group_id FROM skills WHERE id = :id"),
                {"id": str(skill_id)},
            ).one()
        assert group_row.persona_name == "Finance"
        assert skill_row.group_id == group_id

        # --- up again -------------------------------------------------------------
        command.upgrade(db.cfg, "0085")
        with engine.begin() as conn:
            personas_count_up2 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM personas")
            ).scalar_one()
            attachments_count_up2 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM persona_skills")
            ).scalar_one()
        assert personas_count_up2 == 1, "re-upgrading must recreate the backfilled persona"
        assert attachments_count_up2 == 1, (
            "re-upgrading must recreate the backfilled persona_skills row"
        )
    finally:
        engine.dispose()


def test_conversation_personas_table_schema_and_nullability(db_engine):
    """conversation_personas: id/conversation_id/persona_id/position/created_at
    all NOT NULL (``position`` was added later)."""
    inspector = sqlalchemy.inspect(db_engine)
    cols = {c["name"]: c for c in inspector.get_columns("conversation_personas")}
    assert cols["id"]["nullable"] is False
    assert cols["conversation_id"]["nullable"] is False
    assert cols["persona_id"]["nullable"] is False
    assert cols["position"]["nullable"] is False
    assert cols["created_at"]["nullable"] is False


def test_conversation_personas_unique_rejects_duplicate_selection(db_engine):
    """UNIQUE(conversation_id, persona_id) rejects selecting the same persona
    twice for the same conversation, but a DIFFERENT conversation may select
    the same persona freely (many-to-many across conversations)."""
    with db_engine.begin() as conn:
        model_id = _insert_provider_and_model(conn)
        group_id = _insert_skill_group(conn, model_id)
        persona_id = _insert_persona(conn, skill_group_id=group_id)
        user_id = _insert_role_and_user(conn)
        conversation_id = _insert_conversation(conn, user_id=user_id)
        _insert_conversation_persona(conn, conversation_id=conversation_id, persona_id=persona_id)

    with pytest.raises(sqlalchemy.exc.IntegrityError):
        with db_engine.begin() as conn:
            _insert_conversation_persona(
                conn, conversation_id=conversation_id, persona_id=persona_id
            )

    # A second, different conversation selecting the SAME persona must succeed.
    with db_engine.begin() as conn:
        conversation_id2 = _insert_conversation(conn, user_id=user_id)
        _insert_conversation_persona(conn, conversation_id=conversation_id2, persona_id=persona_id)
        count = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM conversation_personas WHERE persona_id = :id"),
            {"id": str(persona_id)},
        ).scalar_one()
    assert count == 2, "the same persona must be selectable by two different conversations"


def test_conversation_personas_selecting_several_personas_is_storable(db_engine):
    """The 'scoped' case: one conversation selects MORE THAN ONE persona."""
    with db_engine.begin() as conn:
        model_id = _insert_provider_and_model(conn)
        group_a = _insert_skill_group(conn, model_id, name="group-a")
        group_b = _insert_skill_group(conn, model_id, name="group-b")
        persona_a = _insert_persona(conn, skill_group_id=group_a, name="Sales Ops")
        persona_b = _insert_persona(conn, skill_group_id=group_b, name="Finance")
        user_id = _insert_role_and_user(conn)
        conversation_id = _insert_conversation(conn, user_id=user_id)
        _insert_conversation_persona(
            conn, conversation_id=conversation_id, persona_id=persona_a, position=0
        )
        _insert_conversation_persona(
            conn, conversation_id=conversation_id, persona_id=persona_b, position=1
        )

    with db_engine.begin() as conn:
        count = conn.execute(
            sqlalchemy.text(
                "SELECT COUNT(*) FROM conversation_personas WHERE conversation_id = :id"
            ),
            {"id": str(conversation_id)},
        ).scalar_one()
    assert count == 2


def test_conversation_personas_cascade_delete_on_conversation(db_engine):
    """Deleting the conversation cascade-deletes its selection rows."""
    with db_engine.begin() as conn:
        model_id = _insert_provider_and_model(conn)
        group_id = _insert_skill_group(conn, model_id)
        persona_id = _insert_persona(conn, skill_group_id=group_id)
        user_id = _insert_role_and_user(conn)
        conversation_id = _insert_conversation(conn, user_id=user_id)
        _insert_conversation_persona(conn, conversation_id=conversation_id, persona_id=persona_id)

    with db_engine.begin() as conn:
        conn.execute(
            sqlalchemy.text("DELETE FROM conversations WHERE id = :id"),
            {"id": str(conversation_id)},
        )
        count = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM conversation_personas")
        ).scalar_one()
    assert count == 0, "deleting the conversation must cascade-delete its selection rows"


def test_conversation_personas_cascade_delete_on_persona(db_engine):
    """Deleting the persona cascade-deletes any conversation_personas row
    referencing it (decided 2026-09-03:
    the conversation silently loses that persona from its selection)."""
    with db_engine.begin() as conn:
        model_id = _insert_provider_and_model(conn)
        group_id = _insert_skill_group(conn, model_id)
        persona_id = _insert_persona(conn, skill_group_id=group_id)
        user_id = _insert_role_and_user(conn)
        conversation_id = _insert_conversation(conn, user_id=user_id)
        _insert_conversation_persona(conn, conversation_id=conversation_id, persona_id=persona_id)

    with db_engine.begin() as conn:
        conn.execute(
            sqlalchemy.text("DELETE FROM personas WHERE id = :id"), {"id": str(persona_id)}
        )
        count = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM conversation_personas")
        ).scalar_one()
        # The conversation itself must survive — only its selection row goes.
        conv_still_exists = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM conversations WHERE id = :id"),
            {"id": str(conversation_id)},
        ).scalar_one()
    assert count == 0, "deleting the persona must cascade-delete referencing selection rows"
    assert conv_still_exists == 1, "the conversation itself must not be deleted"


def test_conversation_personas_migration_up_down_up_clean(migrated_db):
    """0089 up -> down -> up: table appears, disappears, reappears empty
    (no backfill — a fresh table has nothing to repopulate)."""

    db = migrated_db("head")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        inspector = sqlalchemy.inspect(engine)
        assert "conversation_personas" in inspector.get_table_names()

        command.downgrade(db.cfg, "0088")
        inspector = sqlalchemy.inspect(engine)
        assert "conversation_personas" not in inspector.get_table_names()

        command.upgrade(db.cfg, "head")
        inspector = sqlalchemy.inspect(engine)
        assert "conversation_personas" in inspector.get_table_names()
        with engine.begin() as conn:
            count = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM conversation_personas")
            ).scalar_one()
        assert count == 0
    finally:
        engine.dispose()


def test_0087_backfill_adopts_a_skill_group_created_after_0085_with_no_persona(migrated_db):
    """The gap the prerequisite closed: a skill_group inserted directly
    (simulating the pre-fix legacy `POST /api/admin/skill-groups` path,
    which created no matching persona row before this change's
    `create_skill_group` fix) is adopted by migration 0087's re-run of the
    0085 backfill — the persona-keyed Access page must not find it
    invisible/ungrantable."""
    import importlib

    db = migrated_db("0107")
    # 0107: the last revision with skill groups (0108 drops them).

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            model_id = _insert_provider_and_model(conn)
            # An orphan group — inserted directly, AFTER 0085/0087 already
            # ran, with no corresponding personas row. This is exactly the
            # shape the legacy create_skill_group path used to leave behind.
            orphan_group_id = _insert_skill_group(conn, model_id, persona_name="Orphan Persona")

            personas_before = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM personas WHERE skill_group_id = :gid"),
                {"gid": str(orphan_group_id)},
            ).scalar_one()
        assert personas_before == 0, "sanity: the orphan group has no persona yet"

        mig = importlib.import_module(
            "backend.db.migrations.versions.0087_persona_group_invariant_and_grant_actions"
        )
        with engine.begin() as conn:
            personas_created = mig._backfill(conn)
            assert personas_created == 1

            adopted = conn.execute(
                sqlalchemy.text("SELECT name FROM personas WHERE skill_group_id = :gid"),
                {"gid": str(orphan_group_id)},
            ).one()
        assert adopted.name == "Orphan Persona"

        # The invariant, as a real query: no skill_group without a persona.
        with engine.begin() as conn:
            orphan_count = conn.execute(
                sqlalchemy.text(
                    "SELECT count(*) FROM skill_groups g WHERE NOT EXISTS "
                    "(SELECT 1 FROM personas WHERE skill_group_id = g.id)"
                )
            ).scalar_one()
        assert orphan_count == 0
    finally:
        engine.dispose()


def test_0087_does_not_resurrect_a_deliberately_detached_persona_skill(migrated_db):
    """Migration 0085's ``persona_skills`` half
    of the backfill must NOT be re-run by 0087 — a skill attached (by
    0085's own original backfill) then explicitly DETACHED via
    ``detach_skill_from_persona`` (deletes only the ``persona_skills`` row;
    ``skills.group_id`` is left untouched) must stay detached across this
    migration, not resurrected. The sequence:
    attach (via 0085) -> 1 row -> detach -> 0 rows -> migrate (0087) ->
    still 0, not back to 1."""

    db = migrated_db("0086")
    # Stop BEFORE 0087 — insert the group+skill first, then let 0086's own
    # already-applied 0085 backfill attach it, mirroring the order a real
    # deployment would see (0085 backfills at ITS revision; 0087 re-runs
    # later against whatever state exists then).

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            model_id = _insert_provider_and_model(conn)
            group_id = _insert_skill_group(conn, model_id, persona_name="Detach Persona")
            skill_id = _insert_skill_head(conn, group_id=group_id)

        # Nothing has backfilled THIS group/skill yet (0085 already ran,
        # before this group existed) — confirm the pre-condition, then
        # simulate what the backfill established for a group/skill that
        # existed at ITS revision: attach the skill to its group's persona.
        # (There is no persona for this brand-new group yet either — insert
        # both directly, standing in for "0085 already did this".)
        with engine.begin() as conn:
            persona_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO personas (id, skill_group_id, name, model_id) "
                    "VALUES (:id, :gid, :name, :model_id)"
                ),
                {
                    "id": str(persona_id),
                    "gid": str(group_id),
                    "name": "Detach Persona",
                    "model_id": str(model_id),
                },
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO persona_skills (id, persona_id, skill_id) VALUES (:id, :pid, :sid)"
                ),
                {"id": str(uuid.uuid4()), "pid": str(persona_id), "sid": str(skill_id)},
            )

        attached_before = _count_persona_skill(engine, persona_id, skill_id)
        assert attached_before == 1, "sanity: the skill starts attached"

        # Deliberate detach (the detach_skill_from_persona — deletes ONLY
        # the persona_skills row; skills.group_id is untouched).
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "DELETE FROM persona_skills WHERE persona_id = :pid AND skill_id = :sid"
                ),
                {"pid": str(persona_id), "sid": str(skill_id)},
            )
        assert _count_persona_skill(engine, persona_id, skill_id) == 0, "sanity: detached"

        command.upgrade(db.cfg, "head")

        assert _count_persona_skill(engine, persona_id, skill_id) == 0, (
            "migration 0087 must NOT resurrect a deliberately detached persona_skills row"
        )
    finally:
        engine.dispose()


def test_0087_extends_admin_action_check_with_persona_granted_and_revoked(migrated_db):
    """The audit_admin_actions CHECK accepts persona_granted/persona_revoked
    after migration 0087 (mirrors 0086's own coverage pattern for the
    identical CHECK-extension shape)."""

    db = migrated_db("head")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            admin_user_id = _insert_role_and_user(conn)
            for action_type in ("persona_granted", "persona_revoked"):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO audit_admin_actions "
                        "(id, admin_user_id, action_type, status) "
                        "VALUES (:id, :admin_user_id, :action_type, 'confirmed')"
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "admin_user_id": str(admin_user_id),
                        "action_type": action_type,
                    },
                )
    finally:
        engine.dispose()


def test_0087_migration_up_down_up_clean(migrated_db):
    """Downgrade restores the pre-0087 CHECK (the backfill itself is not
    reversed — see the migration's own docstring); re-upgrading recreates
    the CHECK with both new values, cleanly."""

    db = migrated_db("head")
    command.downgrade(db.cfg, "0086")
    command.upgrade(db.cfg, "head")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            admin_user_id = _insert_role_and_user(conn)
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO audit_admin_actions "
                    "(id, admin_user_id, action_type, status) "
                    "VALUES (:id, :admin_user_id, 'persona_granted', 'confirmed')"
                ),
                {"id": str(uuid.uuid4()), "admin_user_id": str(admin_user_id)},
            )
    finally:
        engine.dispose()


def test_automations_user_id_is_now_nullable(db_engine):
    """An automations row with user_id NULL (an admin blueprint) is
    storable; published defaults to false."""
    with db_engine.begin() as conn:
        automation_id = _insert_blueprint(conn, user_id=None)
        row = conn.execute(
            sqlalchemy.text("SELECT user_id, published FROM automations WHERE id = :id"),
            {"id": str(automation_id)},
        ).one()
    assert row.user_id is None
    assert row.published is False


def test_automation_instances_table_schema_and_nullability(db_engine):
    """automation_instances: id/blueprint_id/user_id/enabled/status/
    created_at/updated_at NOT NULL; last_run_at/last_error/conversation_id
    nullable."""
    inspector = sqlalchemy.inspect(db_engine)
    cols = {c["name"]: c for c in inspector.get_columns("automation_instances")}
    assert cols["id"]["nullable"] is False
    assert cols["blueprint_id"]["nullable"] is False
    assert cols["user_id"]["nullable"] is False
    assert cols["enabled"]["nullable"] is False
    assert cols["status"]["nullable"] is False
    assert cols["last_run_at"]["nullable"] is True
    assert cols["last_error"]["nullable"] is True
    assert cols["conversation_id"]["nullable"] is True
    assert cols["created_at"]["nullable"] is False
    assert cols["updated_at"]["nullable"] is False


def test_automation_instance_steps_table_schema_and_nullability(db_engine):
    """automation_instance_steps: id/instance_id/step_id/params/created_at/
    updated_at NOT NULL; next_run_at/delivery_conversation_id nullable."""
    inspector = sqlalchemy.inspect(db_engine)
    cols = {c["name"]: c for c in inspector.get_columns("automation_instance_steps")}
    assert cols["id"]["nullable"] is False
    assert cols["instance_id"]["nullable"] is False
    assert cols["step_id"]["nullable"] is False
    assert cols["params"]["nullable"] is False
    assert cols["next_run_at"]["nullable"] is True
    assert cols["delivery_conversation_id"]["nullable"] is True
    assert cols["created_at"]["nullable"] is False
    assert cols["updated_at"]["nullable"] is False


def test_automation_runs_table_schema_and_nullability(db_engine):
    """automation_runs: id/instance_id/trigger/started_at/status NOT NULL;
    finished_at/token_usage/error nullable."""
    inspector = sqlalchemy.inspect(db_engine)
    cols = {c["name"]: c for c in inspector.get_columns("automation_runs")}
    assert cols["id"]["nullable"] is False
    assert cols["instance_id"]["nullable"] is False
    assert cols["trigger"]["nullable"] is False
    assert cols["started_at"]["nullable"] is False
    assert cols["finished_at"]["nullable"] is True
    assert cols["status"]["nullable"] is False
    assert cols["token_usage"]["nullable"] is True
    assert cols["error"]["nullable"] is True


def test_automation_run_deliveries_table_schema_and_nullability(db_engine):
    """automation_run_deliveries: id/run_id/step_id/conversation_id/
    created_at all NOT NULL."""
    inspector = sqlalchemy.inspect(db_engine)
    cols = {c["name"]: c for c in inspector.get_columns("automation_run_deliveries")}
    assert cols["id"]["nullable"] is False
    assert cols["run_id"]["nullable"] is False
    assert cols["step_id"]["nullable"] is False
    assert cols["conversation_id"]["nullable"] is False
    assert cols["created_at"]["nullable"] is False


def test_persona_automations_table_schema_and_nullability(db_engine):
    """persona_automations: id/persona_id/automation_id/created_at all NOT
    NULL — mirrors persona_skills exactly."""
    inspector = sqlalchemy.inspect(db_engine)
    cols = {c["name"]: c for c in inspector.get_columns("persona_automations")}
    assert cols["id"]["nullable"] is False
    assert cols["persona_id"]["nullable"] is False
    assert cols["automation_id"]["nullable"] is False
    assert cols["created_at"]["nullable"] is False


def test_automation_instances_unique_blueprint_user(db_engine):
    """UNIQUE(blueprint_id, user_id) rejects a second instance of the same
    blueprint for the same user, but a DIFFERENT user enabling the same
    blueprint succeeds (many instances per blueprint)."""
    with db_engine.begin() as conn:
        user_a = _insert_role_and_user(conn)
        user_b = _insert_role_and_user(conn)
        blueprint_id = _insert_blueprint(conn, user_id=user_a)
        _insert_automation_instance(conn, blueprint_id=blueprint_id, user_id=user_a)

    with pytest.raises(sqlalchemy.exc.IntegrityError):
        with db_engine.begin() as conn:
            _insert_automation_instance(conn, blueprint_id=blueprint_id, user_id=user_a)

    # A different user enabling the same blueprint must succeed.
    with db_engine.begin() as conn:
        _insert_automation_instance(conn, blueprint_id=blueprint_id, user_id=user_b)
        count = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM automation_instances WHERE blueprint_id = :b"),
            {"b": str(blueprint_id)},
        ).scalar_one()
    assert count == 2


def test_automation_instance_steps_unique_instance_step(db_engine):
    """UNIQUE(instance_id, step_id) rejects a duplicate runtime-state row for
    the same (instance, step) pair."""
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

    with pytest.raises(sqlalchemy.exc.IntegrityError):
        with db_engine.begin() as conn:
            _insert_automation_instance_step(conn, instance_id=instance_id, step_id=step_id)


def test_automation_runs_status_check_accepts_every_valid_value(db_engine):
    """ck_automation_runs_status accepts every AutomationRunStatus value."""
    valid_statuses = (
        "running",
        "success",
        "error",
        "rbac_denied",
        "policy_blocked",
        "autonomy_denied",
        "clarification",
        "paused_reconsent",
    )
    with db_engine.begin() as conn:
        user_id = _insert_role_and_user(conn)
        blueprint_id = _insert_blueprint(conn, user_id=user_id)
        instance_id = _insert_automation_instance(conn, blueprint_id=blueprint_id, user_id=user_id)
        for status in valid_statuses:
            _insert_automation_run(conn, instance_id=instance_id, status=status)
        count = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM automation_runs WHERE instance_id = :i"),
            {"i": str(instance_id)},
        ).scalar_one()
    assert count == len(valid_statuses)


def test_automation_runs_status_check_rejects_bogus_value(db_engine):
    with db_engine.begin() as conn:
        user_id = _insert_role_and_user(conn)
        blueprint_id = _insert_blueprint(conn, user_id=user_id)
        instance_id = _insert_automation_instance(conn, blueprint_id=blueprint_id, user_id=user_id)
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _insert_automation_run(conn, instance_id=instance_id, status="bogus")
        savepoint.rollback()


def test_automation_runs_trigger_check_rejects_bogus_value(db_engine):
    with db_engine.begin() as conn:
        user_id = _insert_role_and_user(conn)
        blueprint_id = _insert_blueprint(conn, user_id=user_id)
        instance_id = _insert_automation_instance(conn, blueprint_id=blueprint_id, user_id=user_id)
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _insert_automation_run(conn, instance_id=instance_id, trigger="bogus")
        savepoint.rollback()
