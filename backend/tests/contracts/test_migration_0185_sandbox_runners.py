"""Migration 0185 - several sandbox runners.

A real up / down / up on a fresh schema: ``sandbox_runners`` (name unique case-insensitively,
at most one default and the default is enabled, bounded address and check error, user FKs SET
NULL), ``runner_id`` on environments and services (RESTRICT), sessions and containers (SET NULL)
and builds (CASCADE), all NULL for existing rows (the boot seed backfills them), the build
queue's active index now per runner (NULLS NOT DISTINCT), the admin-action CHECK accepting the
eight new actions (and refusing them before), and the downgrade refusing while a second runner
exists or a record points at a non-default runner.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

from backend.db.constants import (
    AdminActionType,
)

T = sqlalchemy.text

NEW_ACTIONS = (
    "sandbox_runner_created",
    "sandbox_runner_updated",
    "sandbox_runner_deleted",
    "sandbox_runner_token_set",
    "sandbox_runner_token_cleared",
    "sandbox_runner_default_changed",
    "environment_runner_changed",
    "service_runner_changed",
)
RUNNER_COLUMNS = (
    "execution_environments",
    "services",
    "environment_sessions",
    "service_containers",
    "environment_builds",
)


def _constraint(engine, name: str) -> str | None:
    with engine.connect() as conn:
        return conn.execute(
            T("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
            {"n": name},
        ).scalar_one_or_none()


def _refused(engine, sql: str, params: dict | None = None) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params or {})
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _tables(engine) -> set[str]:
    return set(sqlalchemy.inspect(engine).get_table_names())


def _columns(engine, table: str) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}


_RUNNER = (
    "INSERT INTO sandbox_runners (id, display_name, base_url, is_default, enabled) "
    "VALUES (:i, :n, 'http://localhost:8100', :d, :e)"
)


def _runner(engine, name: str, *, default: bool = False, enabled: bool = True) -> uuid.UUID:
    runner_id = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(T(_RUNNER), {"i": runner_id, "n": name, "d": default, "e": enabled})
    return runner_id


def _server(engine, kind: str) -> uuid.UUID:
    server_id = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, :n, :k)"),
            {"i": server_id, "n": f"{kind}-{server_id}", "k": kind},
        )
        if kind == "environment":
            conn.execute(T("INSERT INTO execution_environments (id) VALUES (:i)"), {"i": server_id})
        else:
            conn.execute(
                T("INSERT INTO services (id, runtime) VALUES (:i, 'python')"), {"i": server_id}
            )
    return server_id


_BUILD = (
    "INSERT INTO environment_builds (id, environment_id, image_hash, base_image, packages, "
    "status, runner_id) VALUES (:i, :e, :h, 'debian:12', '{}', :s, :r)"
)


def test_up_down_up(migrated_db):
    db = migrated_db("0184")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "sandbox_runners" not in _tables(engine)
        for table in RUNNER_COLUMNS:
            assert "runner_id" not in _columns(engine, table)
        env = _server(engine, "environment")
        before = _constraint(engine, "ck_audit_admin_actions_action_type")
        assert all(a not in before for a in NEW_ACTIONS)

        command.upgrade(db.cfg, "0185")
        assert "sandbox_runners" in _tables(engine)
        for table in RUNNER_COLUMNS:
            assert "runner_id" in _columns(engine, table)
        after = _constraint(engine, "ck_audit_admin_actions_action_type")
        assert all(a in after for a in NEW_ACTIONS)
        with engine.begin() as conn:
            # Existing records stay NULL (= the default): the boot seed backfills live rows.
            assert (
                conn.execute(
                    T("SELECT runner_id FROM execution_environments WHERE id = :i"), {"i": env}
                ).scalar_one()
                is None
            )

        assert "sandbox_runner_seeded" in _columns(engine, "system_config")
        command.downgrade(db.cfg, "0184")
        assert "sandbox_runner_seeded" not in _columns(engine, "system_config")
        assert "sandbox_runners" not in _tables(engine)
        for table in RUNNER_COLUMNS:
            assert "runner_id" not in _columns(engine, table)
        assert all(
            a not in _constraint(engine, "ck_audit_admin_actions_action_type") for a in NEW_ACTIONS
        )

        command.upgrade(db.cfg, "head")
        assert "sandbox_runners" in _tables(engine)
    finally:
        engine.dispose()


def test_runner_table_constraints(migrated_db):
    db = migrated_db("head")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        first = _runner(engine, "Render box", default=True)
        with engine.begin() as conn:
            row = conn.execute(
                T(
                    "SELECT enabled, token, tls_ca, checked_at, check_ok, check_error, "
                    "reported_runner_id FROM sandbox_runners WHERE id = :i"
                ),
                {"i": first},
            ).one()
        assert row[0] is True and row[1:] == (None, None, None, None, None, None)
        # Unique case-insensitively.
        assert _refused(
            engine, _RUNNER, {"i": uuid.uuid4(), "n": "RENDER BOX", "d": False, "e": True}
        )
        # At most one default.
        assert _refused(engine, _RUNNER, {"i": uuid.uuid4(), "n": "Two", "d": True, "e": True})
        assert not _refused(engine, _RUNNER, {"i": uuid.uuid4(), "n": "Two", "d": False, "e": True})
        # The default is enabled.
        with engine.begin() as conn:
            conn.execute(T("UPDATE sandbox_runners SET is_default = false"))
        assert _refused(engine, _RUNNER, {"i": uuid.uuid4(), "n": "Off", "d": True, "e": False})
        # Bounds and the blank name.
        too_long = "http://x/" + "a" * 2050
        assert _refused(
            engine,
            "UPDATE sandbox_runners SET base_url = :u WHERE id = :i",
            {"u": too_long, "i": first},
        )
        assert _refused(
            engine,
            "UPDATE sandbox_runners SET check_error = :e WHERE id = :i",
            {"e": "x" * 501, "i": first},
        )
        assert _refused(
            engine, "UPDATE sandbox_runners SET display_name = '  ' WHERE id = :i", {"i": first}
        )
        # The user FKs are SET NULL.
        user_id = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:i, 'a@t.com', 'u', 'sub', 'user')"
                ),
                {"i": user_id},
            )
            conn.execute(
                T("UPDATE sandbox_runners SET created_by = :u WHERE id = :i"),
                {"u": user_id, "i": first},
            )
            conn.execute(T("DELETE FROM users WHERE id = :i"), {"i": user_id})
            assert (
                conn.execute(
                    T("SELECT created_by FROM sandbox_runners WHERE id = :i"), {"i": first}
                ).scalar_one()
                is None
            )
    finally:
        engine.dispose()


def test_runner_foreign_keys(migrated_db):
    db = migrated_db("head")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        runner = _runner(engine, "R1", default=True)
        env, service = _server(engine, "environment"), _server(engine, "service")
        with engine.begin() as conn:
            conn.execute(
                T("UPDATE execution_environments SET runner_id = :r WHERE id = :i"),
                {"r": runner, "i": env},
            )
            conn.execute(
                T("UPDATE services SET runner_id = :r WHERE id = :i"), {"r": runner, "i": service}
            )
            conn.execute(
                T(_BUILD),
                {"i": uuid.uuid4(), "e": env, "h": "a" * 64, "s": "queued", "r": runner},
            )
        # A runner a record points at cannot be deleted (RESTRICT).
        assert _refused(engine, "DELETE FROM sandbox_runners WHERE id = :i", {"i": runner})
        with engine.begin() as conn:
            conn.execute(T("UPDATE execution_environments SET runner_id = NULL"))
        assert _refused(engine, "DELETE FROM sandbox_runners WHERE id = :i", {"i": runner})
        with engine.begin() as conn:
            conn.execute(T("UPDATE services SET runner_id = NULL"))
            conn.execute(T("UPDATE sandbox_runners SET is_default = false"))
            # Builds go with the runner (CASCADE).
            conn.execute(T("DELETE FROM sandbox_runners WHERE id = :i"), {"i": runner})
            assert conn.execute(T("SELECT count(*) FROM environment_builds")).scalar_one() == 0
        # Sessions and containers keep their history (SET NULL).
        for table in ("environment_sessions", "service_containers"):
            with engine.connect() as conn:
                deltype = conn.execute(
                    T(
                        "SELECT confdeltype FROM pg_constraint "
                        "WHERE conrelid = CAST(:t AS regclass) AND contype = 'f' "
                        "AND confrelid = 'sandbox_runners'::regclass"
                    ),
                    {"t": table},
                ).scalar_one()
            assert deltype == "n", table
    finally:
        engine.dispose()


def test_active_build_is_unique_per_runner(migrated_db):
    db = migrated_db("head")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        a, b = _runner(engine, "A", default=True), _runner(engine, "B")
        env = _server(engine, "environment")

        def build(runner, status="queued"):
            return {"i": uuid.uuid4(), "e": env, "h": "c" * 64, "s": status, "r": runner}

        assert not _refused(engine, _BUILD, build(a))
        assert _refused(engine, _BUILD, build(a))  # the same runner: one active build
        assert not _refused(engine, _BUILD, build(b))  # another runner: its own
        # NULL (the implicit dev runner) counts as one runner: NULLS NOT DISTINCT.
        assert not _refused(engine, _BUILD, build(None))
        assert _refused(engine, _BUILD, build(None))
    finally:
        engine.dispose()


def test_downgrade_refuses_a_second_runner_and_a_record_on_a_non_default_runner(migrated_db):
    db = migrated_db("head")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        default = _runner(engine, "Default", default=True)
        other = _runner(engine, "Other")
        with pytest.raises(RuntimeError, match="more than one"):
            command.downgrade(db.cfg, "0184")
        assert "sandbox_runners" in _tables(engine)  # nothing was dropped

        with engine.begin() as conn:
            conn.execute(T("DELETE FROM sandbox_runners WHERE id = :i"), {"i": other})
        env = _server(engine, "environment")
        with engine.begin() as conn:
            conn.execute(
                T("UPDATE sandbox_runners SET is_default = false WHERE id = :i"), {"i": default}
            )
            # A lone runner that is not the default: a record on it cannot be expressed after.
            conn.execute(
                T("UPDATE execution_environments SET runner_id = :r WHERE id = :i"),
                {"r": default, "i": env},
            )
        with pytest.raises(RuntimeError, match="not the default"):
            command.downgrade(db.cfg, "0184")
        assert "runner_id" in _columns(engine, "execution_environments")

        with engine.begin() as conn:
            conn.execute(T("UPDATE sandbox_runners SET is_default = true"))
        command.downgrade(db.cfg, "0184")  # the default only: allowed
        assert "sandbox_runners" not in _tables(engine)
    finally:
        engine.dispose()


def test_enum_parity_with_the_admin_action_check(migrated_db):
    db = migrated_db("head")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        admin = _constraint(engine, "ck_audit_admin_actions_action_type")
        for member in AdminActionType:
            assert f"'{member.value}'" in admin
    finally:
        engine.dispose()
