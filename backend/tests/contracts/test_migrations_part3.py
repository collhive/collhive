"""Migration contract tests, part 3 of 8 (split from test_migrations.py)."""

import uuid

import pytest
import sqlalchemy
from alembic import command

from backend.tests.fixtures.migration_contracts import (
    _insert_automation_block_with_source,
    _insert_full_skill_stack,
    _insert_mcp_server,
    _insert_persona,
    _insert_persona_skill,
    _insert_provider_and_model,
    _insert_role_and_user,
    _insert_skill,
    _insert_skill_group,
    _insert_skill_head,
    _insert_skill_tool,
)


def test_personal_skill_cascades_from_its_owner_and_its_home_persona(db_engine):
    """A personal skill (``skills.owner_user_id`` + ``owner_persona_id``,
    migration 0139) is deleted along with its owner AND along
    with its home persona (both FKs CASCADE); the persona survives the
    owner's delete, a shared skill survives both, and the CHECK refuses an
    owner without a home persona (and the reverse)."""
    with db_engine.begin() as conn:
        user_id = _insert_role_and_user(conn)
        other_user = _insert_role_and_user(conn)
        model_id = _insert_provider_and_model(conn)
        persona_a = _insert_persona(
            conn, skill_group_id=uuid.uuid4(), name="Home A", model_id=model_id
        )
        persona_b = _insert_persona(
            conn, skill_group_id=uuid.uuid4(), name="Home B", model_id=model_id
        )
        shared_id = uuid.uuid4()
        mine_a, mine_b = uuid.uuid4(), uuid.uuid4()
        insert = sqlalchemy.text(
            "INSERT INTO skills (id, name, display_name, owner_user_id, owner_persona_id) "
            "VALUES (:id, :n, :n, :u, :p)"
        )
        conn.execute(insert, {"id": str(shared_id), "n": "shared", "u": None, "p": None})
        conn.execute(
            insert,
            {"id": str(mine_a), "n": "mine-a", "u": str(user_id), "p": str(persona_a)},
        )
        conn.execute(
            insert,
            {"id": str(mine_b), "n": "mine-b", "u": str(other_user), "p": str(persona_b)},
        )

        for half in ({"u": str(user_id), "p": None}, {"u": None, "p": str(persona_a)}):
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                with conn.begin_nested():
                    conn.execute(insert, {"id": str(uuid.uuid4()), "n": "half", **half})

        def alive() -> set[str]:
            return {
                r[0]
                for r in conn.execute(
                    sqlalchemy.text(
                        "SELECT name FROM skills WHERE name IN ('shared','mine-a','mine-b')"
                    )
                ).all()
            }

        assert alive() == {"shared", "mine-a", "mine-b"}
        conn.execute(sqlalchemy.text("DELETE FROM users WHERE id = :id"), {"id": str(user_id)})
        assert alive() == {"shared", "mine-b"}
        assert (
            conn.execute(
                sqlalchemy.text("SELECT count(*) FROM personas WHERE id = :p"),
                {"p": str(persona_a)},
            ).scalar_one()
            == 1
        )
        conn.execute(sqlalchemy.text("DELETE FROM personas WHERE id = :p"), {"p": str(persona_b)})
        assert alive() == {"shared"}


def test_skill_tools_backfill_creates_one_row_per_skill_incl_messy_data(migrated_db):
    """Migration 0081: every pre-existing skill (0080 schema) gets exactly
    one skill_tools row mirroring its (mcp_server_id, mcp_tool) — including
    the messy-data cases:
      - a skill with a blank mcp_tool ('') is copied verbatim, not skipped
        or rejected;
      - the SAME (server, tool) pair bound by two DIFFERENT skills backfills
        independently for each (legal — UNIQUE is per-skill)."""

    db = migrated_db("0080")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            model_id = _insert_provider_and_model(conn)
            group_id = _insert_skill_group(conn, model_id)
            server_id = _insert_mcp_server(conn)

            normal_skill_id = _insert_skill(
                conn, group_id=group_id, mcp_server_id=server_id, mcp_tool="get_balance"
            )
            blank_tool_skill_id = _insert_skill(
                conn, group_id=group_id, mcp_server_id=server_id, mcp_tool=""
            )
            # Same (server, tool) as normal_skill_id, but a different skill —
            # legal duplication across skills.
            sibling_skill_id = _insert_skill(
                conn, group_id=group_id, mcp_server_id=server_id, mcp_tool="get_balance"
            )

        # --- upgrade to 0081: backfill happens ----------------------------------
        command.upgrade(db.cfg, "0081")

        with engine.begin() as conn:
            rows = {
                row.skill_id: (row.mcp_server_id, row.mcp_tool)
                for row in conn.execute(
                    sqlalchemy.text("SELECT skill_id, mcp_server_id, mcp_tool FROM skill_tools")
                ).all()
            }

        assert rows[normal_skill_id] == (server_id, "get_balance")
        assert rows[blank_tool_skill_id] == (server_id, ""), (
            "a blank mcp_tool must be copied verbatim, not skipped or rejected"
        )
        assert rows[sibling_skill_id] == (server_id, "get_balance"), (
            "the same (server, tool) pair bound by a different skill must "
            "backfill independently — legal, UNIQUE is per-skill"
        )
        assert len(rows) == 3, "exactly one skill_tools row per pre-existing skill"
    finally:
        engine.dispose()


def test_skill_tools_backfill_dangling_server_is_structurally_impossible(migrated_db):
    """The 'mcp_server_id points at a row that no longer exists' messy-data
    case cannot arise: skills.mcp_server_id has been NOT NULL + ON DELETE
    RESTRICT since migration 0001, so Postgres itself refuses to let a skill
    row reference a nonexistent server, well before the 0081 backfill would
    ever run. This test proves the premise the migration's defensive check
    relies on, at the 0080 schema (pre-migration)."""

    db = migrated_db("0080")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            model_id = _insert_provider_and_model(conn)
            group_id = _insert_skill_group(conn, model_id)

        with pytest.raises(sqlalchemy.exc.IntegrityError):
            with engine.begin() as conn:
                _insert_skill(
                    conn,
                    group_id=group_id,
                    mcp_server_id=uuid.uuid4(),  # never inserted into mcp_servers
                    mcp_tool="whatever",
                )
    finally:
        engine.dispose()


def test_skill_tools_backfill_idempotent_and_skips_existing(migrated_db):
    """(a) Calling the backfill body a second time directly on the same
    connection (bypassing alembic's revision bookkeeping, which would no-op
    a repeat ``command.upgrade`` to an already-applied revision) creates no
    further rows; (b) a skill that already has a skill_tools row (simulating
    one authored by future application code before this change's readers
    exist) is left alone, not duplicated."""
    import importlib

    db = migrated_db("0080")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            model_id = _insert_provider_and_model(conn)
            group_id = _insert_skill_group(conn, model_id)
            server_id = _insert_mcp_server(conn)
            plain_skill_id = _insert_skill(
                conn, group_id=group_id, mcp_server_id=server_id, mcp_tool="tool_a"
            )

        command.upgrade(db.cfg, "0081")

        with engine.begin() as conn:
            count_after_up1 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM skill_tools")
            ).scalar_one()
        assert count_after_up1 == 1

        mig = importlib.import_module("backend.db.migrations.versions.0081_skill_tools")
        with engine.begin() as conn:
            created = mig._backfill_skill_tools(conn)
            assert created == 0, "a second run must backfill nothing further"

            count_after_second_run = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM skill_tools WHERE skill_id = :id"),
                {"id": str(plain_skill_id)},
            ).scalar_one()
            assert count_after_second_run == 1, "no duplicate row after a second backfill run"
    finally:
        engine.dispose()


def test_skill_tools_migration_up_down_up_clean(migrated_db):
    """Reversibility: downgrade drops skill_tools (and with it the
    backfilled rows — no sentinel trick needed, unlike migration 0079,
    because nothing needs to distinguish backfilled rows from later ones)
    plus the two new skills columns; re-upgrading recreates the table and
    re-backfills identically."""

    db = migrated_db("0080")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            model_id = _insert_provider_and_model(conn)
            group_id = _insert_skill_group(conn, model_id)
            server_id = _insert_mcp_server(conn)
            skill_id = _insert_skill(
                conn, group_id=group_id, mcp_server_id=server_id, mcp_tool="tool_a"
            )

        # --- up ---------------------------------------------------------------
        command.upgrade(db.cfg, "0081")
        inspector = sqlalchemy.inspect(engine)
        assert "skill_tools" in inspector.get_table_names()
        with engine.begin() as conn:
            count_after_up1 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM skill_tools WHERE skill_id = :id"),
                {"id": str(skill_id)},
            ).scalar_one()
        assert count_after_up1 == 1

        # --- down ---------------------------------------------------------------
        command.downgrade(db.cfg, "0080")
        inspector = sqlalchemy.inspect(engine)
        assert "skill_tools" not in inspector.get_table_names()
        skills_columns = {c["name"] for c in inspector.get_columns("skills")}
        assert "expects" not in skills_columns
        assert "owner_user_id" not in skills_columns
        # The skill row itself (authoritative mcp_server_id/mcp_tool columns)
        # must be completely unaffected by the downgrade.
        with engine.begin() as conn:
            skill_row = conn.execute(
                sqlalchemy.text("SELECT mcp_server_id, mcp_tool FROM skills WHERE id = :id"),
                {"id": str(skill_id)},
            ).one()
        assert skill_row.mcp_server_id == server_id
        assert skill_row.mcp_tool == "tool_a"

        # --- up again -------------------------------------------------------------
        command.upgrade(db.cfg, "0081")
        with engine.begin() as conn:
            count_after_up2 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM skill_tools WHERE skill_id = :id"),
                {"id": str(skill_id)},
            ).scalar_one()
        assert count_after_up2 == 1, "re-upgrading must recreate the backfilled row"
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Migration 0083 — skill_tools becomes authoritative
# ---------------------------------------------------------------------------


def test_0083_backfills_skills_mutating_onto_every_skill_tools_row(migrated_db):
    """Every skill_tools row for a skill is backfilled with that skill's
    CURRENT skills.mutating value — including a skill with MORE THAN ONE
    skill_tools row (an admin declared a second tool between 0081 shipping
    and 0083 running), which all receive the SAME snapshot value (see
    migration 0083's docstring: this is a one-time snapshot, not an ongoing
    invariant). The legacy skills columns are dropped afterward."""

    db = migrated_db("0082")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            model_id = _insert_provider_and_model(conn)
            group_id = _insert_skill_group(conn, model_id)
            server_id = _insert_mcp_server(conn)

            single_tool_skill = _insert_skill(
                conn, group_id=group_id, mcp_server_id=server_id, mcp_tool="tool_a"
            )
            conn.execute(
                sqlalchemy.text("UPDATE skills SET mutating = true WHERE id = :id"),
                {"id": str(single_tool_skill)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO skill_tools (id, skill_id, mcp_server_id, mcp_tool) "
                    "VALUES (:id, :skill_id, :server_id, :tool)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "skill_id": str(single_tool_skill),
                    "server_id": str(server_id),
                    "tool": "tool_a",
                },
            )

            multi_tool_skill = _insert_skill(
                conn, group_id=group_id, mcp_server_id=server_id, mcp_tool="tool_b"
            )
            conn.execute(
                sqlalchemy.text("UPDATE skills SET mutating = false WHERE id = :id"),
                {"id": str(multi_tool_skill)},
            )
            for tool in ("tool_b", "tool_c"):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO skill_tools (id, skill_id, mcp_server_id, mcp_tool) "
                        "VALUES (:id, :skill_id, :server_id, :tool)"
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "skill_id": str(multi_tool_skill),
                        "server_id": str(server_id),
                        "tool": tool,
                    },
                )

            unclassified_skill = _insert_skill(
                conn, group_id=group_id, mcp_server_id=server_id, mcp_tool="tool_d"
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO skill_tools (id, skill_id, mcp_server_id, mcp_tool) "
                    "VALUES (:id, :skill_id, :server_id, :tool)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "skill_id": str(unclassified_skill),
                    "server_id": str(server_id),
                    "tool": "tool_d",
                },
            )

        command.upgrade(db.cfg, "0083")

        with engine.begin() as conn:
            rows = conn.execute(
                sqlalchemy.text("SELECT skill_id, mcp_tool, mutating FROM skill_tools")
            ).all()

        by_tool = {(str(r.skill_id), r.mcp_tool): r.mutating for r in rows}
        assert by_tool[(str(single_tool_skill), "tool_a")] is True
        assert by_tool[(str(multi_tool_skill), "tool_b")] is False
        assert by_tool[(str(multi_tool_skill), "tool_c")] is False, (
            "a second skill_tools row on the SAME skill must receive the SAME "
            "snapshot mutating value as the skill's other row"
        )
        assert by_tool[(str(unclassified_skill), "tool_d")] is None

        # The legacy columns are gone.
        inspector = sqlalchemy.inspect(engine)
        skills_columns = {c["name"] for c in inspector.get_columns("skills")}
        assert "mcp_server_id" not in skills_columns
        assert "mcp_tool" not in skills_columns
        assert "mutating" not in skills_columns
    finally:
        engine.dispose()


def test_0083_downgrade_picks_oldest_skill_tools_row_and_is_lossy_for_multi_tool_skills(
    migrated_db,
):
    """Downgrade restores skills.mcp_server_id/mcp_tool/mutating from each
    skill's OLDEST skill_tools row (documented as lossy — see migration
    0083's docstring); a NEWER declared tool on the same skill is silently
    dropped, not merged or erroring."""
    from datetime import UTC, datetime

    db = migrated_db("0083")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            skill_id, group_id, server_id = _insert_full_skill_stack(conn, mcp_tool="oldest_tool")
            # Force a deterministic created_at ordering: backdate the
            # auto-inserted row from _insert_full_skill_stack, then insert a
            # second, later-created row for the same skill.
            conn.execute(
                sqlalchemy.text(
                    "UPDATE skill_tools SET created_at = :t, mutating = false "
                    "WHERE skill_id = :id AND mcp_tool = 'oldest_tool'"
                ),
                {"t": datetime(2020, 1, 1, tzinfo=UTC), "id": str(skill_id)},
            )
            _insert_skill_tool(
                conn,
                skill_id=skill_id,
                mcp_server_id=server_id,
                mcp_tool="newest_tool",
                mutating=True,
            )

        command.downgrade(db.cfg, "0082")

        with engine.begin() as conn:
            row = conn.execute(
                sqlalchemy.text(
                    "SELECT mcp_server_id, mcp_tool, mutating FROM skills WHERE id = :id"
                ),
                {"id": str(skill_id)},
            ).one()
        assert row.mcp_tool == "oldest_tool", "downgrade must pick the OLDEST declared row"
        assert row.mutating is False
        assert str(row.mcp_server_id) == str(server_id)
    finally:
        engine.dispose()


def test_0083_downgrade_raises_for_a_skill_with_zero_skill_tools_rows(migrated_db):
    """A skill that reaches zero skill_tools rows (legal now) has no
    historically-valid value to backfill the NOT NULL legacy columns with —
    downgrade must fail loudly, not silently leave them NULL or invent one."""

    db = migrated_db("0083")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            model_id = _insert_provider_and_model(conn)
            group_id = _insert_skill_group(conn, model_id)
            _insert_skill_head(conn, group_id=group_id)
            # Deliberately NO skill_tools row for this skill.

        with pytest.raises(RuntimeError, match="zero skill_tools rows"):
            command.downgrade(db.cfg, "0082")
    finally:
        engine.dispose()


def test_0083_migration_up_down_up_clean(migrated_db):
    """Structural round trip: upgrading to 0083 drops the legacy columns and
    adds skill_tools.mutating; downgrading restores them; re-upgrading is
    clean (mirrors the 0081 up/down/up test's precedent)."""

    db = migrated_db("0082")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            model_id = _insert_provider_and_model(conn)
            group_id = _insert_skill_group(conn, model_id)
            server_id = _insert_mcp_server(conn)
            skill_id = _insert_skill(
                conn, group_id=group_id, mcp_server_id=server_id, mcp_tool="tool_a"
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO skill_tools (id, skill_id, mcp_server_id, mcp_tool) "
                    "VALUES (:id, :skill_id, :server_id, 'tool_a')"
                ),
                {"id": str(uuid.uuid4()), "skill_id": str(skill_id), "server_id": str(server_id)},
            )

        command.upgrade(db.cfg, "0083")
        inspector = sqlalchemy.inspect(engine)
        st_columns = {c["name"] for c in inspector.get_columns("skill_tools")}
        assert "mutating" in st_columns
        skills_columns = {c["name"] for c in inspector.get_columns("skills")}
        assert "mcp_server_id" not in skills_columns

        command.downgrade(db.cfg, "0082")
        inspector = sqlalchemy.inspect(engine)
        skills_columns = {c["name"] for c in inspector.get_columns("skills")}
        assert "mcp_server_id" in skills_columns
        st_columns = {c["name"] for c in inspector.get_columns("skill_tools")}
        assert "mutating" not in st_columns

        command.upgrade(db.cfg, "0083")
        inspector = sqlalchemy.inspect(engine)
        skills_columns = {c["name"] for c in inspector.get_columns("skills")}
        assert "mcp_server_id" not in skills_columns
    finally:
        engine.dispose()


def test_ai_step_source_check_accepts_valid_states(db_engine):
    """ck_automation_blocks_source / ck_automation_blocks_source_skill_pairing
    accept: NULL/NULL, free_prompt/NULL, and library_skill/<a real skill>."""
    with db_engine.begin() as conn:
        skill_id, _group_id, _server_id = _insert_full_skill_stack(conn)

        # NULL source / NULL source_skill_id (e.g. a stale pre-0084 row).
        _insert_automation_block_with_source(conn, source=None, source_skill_id=None)
        # free_prompt / NULL.
        _insert_automation_block_with_source(conn, source="free_prompt", source_skill_id=None)
        # library_skill / a real skill.
        _insert_automation_block_with_source(conn, source="library_skill", source_skill_id=skill_id)

        count = conn.execute(sqlalchemy.text("SELECT COUNT(*) FROM automation_blocks")).scalar()
        assert count == 3


def test_ai_step_source_check_rejects_bogus_source_value(db_engine):
    """ck_automation_blocks_source rejects a source outside the closed set."""
    with db_engine.begin() as conn:
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _insert_automation_block_with_source(
                conn, source="not_a_real_source", source_skill_id=None
            )
        savepoint.rollback()


def test_ai_step_source_pairing_check_rejects_library_skill_without_skill_id(db_engine):
    """ck_automation_blocks_source_skill_pairing: library_skill REQUIRES a
    non-NULL source_skill_id — this is the illegal state the task spec calls
    out explicitly."""
    with db_engine.begin() as conn:
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _insert_automation_block_with_source(conn, source="library_skill", source_skill_id=None)
        savepoint.rollback()


def test_ai_step_source_pairing_check_rejects_free_prompt_with_skill_id(db_engine):
    """ck_automation_blocks_source_skill_pairing: free_prompt FORBIDS a
    non-NULL source_skill_id — the other illegal state the task spec calls
    out explicitly."""
    with db_engine.begin() as conn:
        skill_id, _group_id, _server_id = _insert_full_skill_stack(conn)
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _insert_automation_block_with_source(
                conn, source="free_prompt", source_skill_id=skill_id
            )
        savepoint.rollback()


def test_ai_step_source_pairing_check_rejects_skill_id_with_no_source(db_engine):
    """A NULL source with a non-NULL source_skill_id is also illegal — the
    skill id is only meaningful attached to a source that says what to do
    with it."""
    with db_engine.begin() as conn:
        skill_id, _group_id, _server_id = _insert_full_skill_stack(conn)
        savepoint = conn.begin_nested()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _insert_automation_block_with_source(conn, source=None, source_skill_id=skill_id)
        savepoint.rollback()


def test_source_skill_id_restrict_blocks_skill_deletion(migrated_db):
    """source_skill_id is ON DELETE RESTRICT (unlike required_skill_id's SET
    NULL) — a skill a library_skill block dispatches must not silently
    vanish out from under it."""
    engine = sqlalchemy.create_engine(migrated_db("head").sync_url)
    try:
        with engine.begin() as conn:
            skill_id, _group_id, _server_id = _insert_full_skill_stack(conn)
            _insert_automation_block_with_source(
                conn, source="library_skill", source_skill_id=skill_id
            )

        with engine.begin() as conn:
            savepoint = conn.begin_nested()
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                conn.execute(
                    sqlalchemy.text("DELETE FROM skills WHERE id = :id"),
                    {"id": str(skill_id)},
                )
            savepoint.rollback()
    finally:
        engine.dispose()


def test_0084_migration_up_down_up_clean(migrated_db):
    """Structural round trip: upgrading to 0084 adds source/source_skill_id
    (+ their two CHECKs and the FK); downgrading drops them all; re-upgrading
    is clean (mirrors the 0083 up/down/up test's precedent)."""

    db = migrated_db("0083")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            _insert_full_skill_stack(conn)
            # A pre-0084 ai_step row with a live prompt_template — proves the
            # upgrade's data pass wipes it (see migration 0084's docstring).
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO automation_blocks (id, kind, subtype, display_name, config) "
                    "VALUES (gen_random_uuid(), 'action', 'ai_step', 'legacy ai_step', "
                    '\'{"prompt_template": "do the thing"}\'::jsonb)'
                )
            )

        command.upgrade(db.cfg, "0084")
        inspector = sqlalchemy.inspect(engine)
        columns = {c["name"] for c in inspector.get_columns("automation_blocks")}
        assert "source" in columns
        assert "source_skill_id" in columns

        with engine.begin() as conn:
            wiped_config = conn.execute(
                sqlalchemy.text(
                    "SELECT config FROM automation_blocks WHERE display_name = 'legacy ai_step'"
                )
            ).scalar_one()
            assert wiped_config == {}, (
                "the legacy ai_step row's config must be wiped, not carried over"
            )

        command.downgrade(db.cfg, "0083")
        inspector = sqlalchemy.inspect(engine)
        columns = {c["name"] for c in inspector.get_columns("automation_blocks")}
        assert "source" not in columns
        assert "source_skill_id" not in columns

        command.upgrade(db.cfg, "0084")
        inspector = sqlalchemy.inspect(engine)
        columns = {c["name"] for c in inspector.get_columns("automation_blocks")}
        assert "source" in columns
        assert "source_skill_id" in columns
    finally:
        engine.dispose()


def test_personas_table_schema_and_nullability(db_engine):
    """personas: id/name/enabled/created_at/updated_at NOT NULL;
     description/icon_url/model_id nullable; no owner_user_id since 0139
    no skill_group_id since 0108, no backup_model_id since
     0124 (``persona_backup_entries``). persona_skills:
     id/persona_id/skill_id/created_at NOT NULL."""
    inspector = sqlalchemy.inspect(db_engine)

    persona_cols = {c["name"]: c for c in inspector.get_columns("personas")}
    assert persona_cols["id"]["nullable"] is False
    assert "skill_group_id" not in persona_cols
    assert persona_cols["enabled"]["nullable"] is False
    assert "owner_user_id" not in persona_cols
    assert persona_cols["name"]["nullable"] is False
    assert persona_cols["description"]["nullable"] is True
    assert persona_cols["icon_url"]["nullable"] is True
    # No model column since 0166 (``persona_model_entries``).
    assert "model_id" not in persona_cols
    assert "backup_model_id" not in persona_cols
    assert persona_cols["created_at"]["nullable"] is False
    assert persona_cols["updated_at"]["nullable"] is False

    join_cols = {c["name"]: c for c in inspector.get_columns("persona_skills")}
    assert join_cols["id"]["nullable"] is False
    assert join_cols["persona_id"]["nullable"] is False
    assert join_cols["skill_id"]["nullable"] is False
    assert join_cols["created_at"]["nullable"] is False


def test_persona_skills_unique_rejects_duplicate_but_allows_second_persona(db_engine):
    """The many-to-many capability the change exists for: a skill CAN attach
    to a second, different persona (a second persona_skills row for the same
    skill is storable) — but attaching the SAME skill to the SAME persona
    twice is rejected by UNIQUE(persona_id, skill_id)."""
    with db_engine.begin() as conn:
        model_id = _insert_provider_and_model(conn)
        group_a = _insert_skill_group(conn, model_id)
        group_b = _insert_skill_group(conn, model_id)
        persona_a = _insert_persona(conn, skill_group_id=group_a, name="Finance")
        persona_b = _insert_persona(conn, skill_group_id=group_b, name="Ops")
        skill_id = _insert_skill_head(conn, group_id=group_a, name="shared-skill")
        _insert_persona_skill(conn, persona_id=persona_a, skill_id=skill_id)

    # Attaching the same skill to a SECOND, different persona must succeed —
    # this is the entire point of the join being many-to-many capable.
    with db_engine.begin() as conn:
        _insert_persona_skill(conn, persona_id=persona_b, skill_id=skill_id)

    with db_engine.begin() as conn:
        count = conn.execute(
            sqlalchemy.text("SELECT COUNT(*) FROM persona_skills WHERE skill_id = :id"),
            {"id": str(skill_id)},
        ).scalar_one()
    assert count == 2, "the skill must now be attached to two personas"

    # A duplicate attachment (same persona, same skill) must be rejected.
    with pytest.raises(sqlalchemy.exc.IntegrityError):
        with db_engine.begin() as conn:
            _insert_persona_skill(conn, persona_id=persona_a, skill_id=skill_id)


def test_persona_skills_cascade_delete_on_persona_and_skill(db_engine):
    """Both FKs on persona_skills CASCADE — deleting either the persona or
    the skill removes the attachment row (mirrors skill_tools' own CASCADE
    precedent, migration 0081)."""
    with db_engine.begin() as conn:
        model_id = _insert_provider_and_model(conn)
        group_id = _insert_skill_group(conn, model_id)
        persona_id = _insert_persona(conn, skill_group_id=group_id)
        skill_id = _insert_skill_head(conn, group_id=group_id)
        _insert_persona_skill(conn, persona_id=persona_id, skill_id=skill_id)

    with db_engine.begin() as conn:
        conn.execute(
            sqlalchemy.text("DELETE FROM personas WHERE id = :id"), {"id": str(persona_id)}
        )
        count = conn.execute(sqlalchemy.text("SELECT COUNT(*) FROM persona_skills")).scalar_one()
    assert count == 0, "deleting the persona must cascade-delete its persona_skills rows"

    with db_engine.begin() as conn:
        group_id2 = _insert_skill_group(conn, model_id)
        persona_id2 = _insert_persona(conn, skill_group_id=group_id2)
        skill_id2 = _insert_skill_head(conn, group_id=group_id2)
        _insert_persona_skill(conn, persona_id=persona_id2, skill_id=skill_id2)

    with db_engine.begin() as conn:
        conn.execute(sqlalchemy.text("DELETE FROM skills WHERE id = :id"), {"id": str(skill_id2)})
        count2 = conn.execute(sqlalchemy.text("SELECT COUNT(*) FROM persona_skills")).scalar_one()
    assert count2 == 0, "deleting the skill must cascade-delete its persona_skills rows"


def test_personas_backfill_one_per_group_with_copied_fields_and_name_fallback(migrated_db):
    """Migration 0085: every pre-existing skill_group (0084 schema) gets
    exactly one personas row, copying persona_name/persona_description/
    persona_icon_url/subagent_model_id/subagent_backup_model_id verbatim —
    and, when persona_name IS NULL, falling back to the group's own
    (NOT NULL) name."""

    db = migrated_db("0084")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            model_id = _insert_provider_and_model(conn)
            backup_model_id = _insert_provider_and_model(conn)

            # Group with a full persona_name/description/icon_url set — the
            # ordinary case.
            named_group_id = _insert_skill_group(
                conn,
                model_id,
                name="finance-group",
                backup_model_id=backup_model_id,
                persona_name="Acme Finance Specialist",
                persona_description="Handles invoices and expenses",
                persona_icon_url="https://example.com/finance.png",
            )
            # Group with NO persona_name set — must fall back to the
            # group's own internal `name`.
            unnamed_group_id = _insert_skill_group(conn, model_id, name="ops-group")

        # --- upgrade to 0085: backfill happens ----------------------------------
        command.upgrade(db.cfg, "0085")

        with engine.begin() as conn:
            rows = {
                row.skill_group_id: row
                for row in conn.execute(
                    sqlalchemy.text(
                        "SELECT skill_group_id, name, description, icon_url, "
                        "model_id, backup_model_id FROM personas"
                    )
                ).all()
            }

        named = rows[named_group_id]
        assert named.name == "Acme Finance Specialist"
        assert named.description == "Handles invoices and expenses"
        assert named.icon_url == "https://example.com/finance.png"
        assert named.model_id == model_id
        assert named.backup_model_id == backup_model_id

        unnamed = rows[unnamed_group_id]
        assert unnamed.name == "ops-group", (
            "persona_name IS NULL must fall back to the group's own name"
        )
        assert unnamed.description is None
        assert unnamed.icon_url is None
        assert unnamed.backup_model_id is None

        assert len(rows) == 2, "exactly one persona per pre-existing skill_group"
    finally:
        engine.dispose()


def test_persona_skills_backfill_one_per_skill_pointing_at_right_persona(migrated_db):
    """Migration 0085: every pre-existing skill (0084 schema) gets exactly
    one persona_skills row, attached to the persona promoted from that
    skill's CURRENT group_id — including two skills in different groups
    backfilling to two DIFFERENT personas."""

    db = migrated_db("0084")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            model_id = _insert_provider_and_model(conn)
            server_id = _insert_mcp_server(conn)
            group_a = _insert_skill_group(conn, model_id, name="group-a")
            group_b = _insert_skill_group(conn, model_id, name="group-b")
            skill_a1 = _insert_skill_head(conn, group_id=group_a, name="skill-a1")
            skill_a2 = _insert_skill_head(conn, group_id=group_a, name="skill-a2")
            skill_b1 = _insert_skill_head(conn, group_id=group_b, name="skill-b1")
            for skill_id in (skill_a1, skill_a2, skill_b1):
                _insert_skill_tool(
                    conn, skill_id=skill_id, mcp_server_id=server_id, mcp_tool="get_thing"
                )

        command.upgrade(db.cfg, "0085")

        with engine.begin() as conn:
            persona_by_group = dict(
                conn.execute(sqlalchemy.text("SELECT skill_group_id, id FROM personas")).all()
            )
            attachments = {
                row.skill_id: row.persona_id
                for row in conn.execute(
                    sqlalchemy.text("SELECT skill_id, persona_id FROM persona_skills")
                ).all()
            }

        assert attachments[skill_a1] == persona_by_group[group_a]
        assert attachments[skill_a2] == persona_by_group[group_a]
        assert attachments[skill_b1] == persona_by_group[group_b]
        assert len(attachments) == 3, "exactly one persona_skills row per pre-existing skill"
    finally:
        engine.dispose()


def test_personas_backfill_idempotent_and_skips_existing(migrated_db):
    """(a) Calling the backfill body a second time directly on the same
    connection creates no further rows; (b) a group/skill that already has a
    personas/persona_skills row is left alone, not duplicated."""
    import importlib

    db = migrated_db("0084")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            model_id = _insert_provider_and_model(conn)
            server_id = _insert_mcp_server(conn)
            group_id = _insert_skill_group(conn, model_id)
            skill_id = _insert_skill_head(conn, group_id=group_id)
            _insert_skill_tool(conn, skill_id=skill_id, mcp_server_id=server_id, mcp_tool="tool_a")

        command.upgrade(db.cfg, "0085")

        with engine.begin() as conn:
            personas_after_up1 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM personas")
            ).scalar_one()
            attachments_after_up1 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM persona_skills")
            ).scalar_one()
        assert personas_after_up1 == 1
        assert attachments_after_up1 == 1

        mig = importlib.import_module("backend.db.migrations.versions.0085_personas_schema")
        with engine.begin() as conn:
            personas_created, skills_attached = mig._backfill(conn)
            assert personas_created == 0, "a second run must backfill no further personas"
            assert skills_attached == 0, "a second run must backfill no further persona_skills rows"

            personas_after_up2 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM personas")
            ).scalar_one()
            attachments_after_up2 = conn.execute(
                sqlalchemy.text("SELECT COUNT(*) FROM persona_skills")
            ).scalar_one()
        assert personas_after_up2 == 1
        assert attachments_after_up2 == 1
    finally:
        engine.dispose()
