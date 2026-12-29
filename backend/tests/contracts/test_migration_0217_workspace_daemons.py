"""Migration 0217 - workspace daemons. The nullable ``daemons`` column on a workspace and on a
build, the shape CHECK (NULL, or one to four objects), and a downgrade that refuses while a
workspace declares daemons."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
import sqlalchemy
from alembic import command
from sqlalchemy.exc import IntegrityError

from backend.db.models.environments import DAEMONS_CHECK

T = sqlalchemy.text
TABLES = {
    "execution_environments": "ck_execution_environments_daemons",
    "environment_builds": "ck_environment_builds_daemons",
}
DAEMON = {"name": "browser", "command": ["chromium"]}


def _columns(engine, table: str) -> dict[str, dict]:
    return {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns(table)}


def _environment(conn) -> str:
    conn.execute(
        T(
            "INSERT INTO mcp_servers (id, display_name, kind, enabled) "
            "VALUES (gen_random_uuid(), 'Browser', 'environment', false)"
        )
    )
    server = conn.execute(T("SELECT id FROM mcp_servers LIMIT 1")).scalar_one()
    conn.execute(T("INSERT INTO execution_environments (id) VALUES (:s)"), {"s": server})
    return server


def _set(conn, server, daemons) -> None:
    conn.execute(
        T("UPDATE execution_environments SET daemons = CAST(:d AS jsonb) WHERE id = :s"),
        {"d": None if daemons is None else json.dumps(daemons), "s": server},
    )


def _action_check(engine) -> str:
    with engine.connect() as conn:
        return conn.execute(
            T(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_audit_admin_actions_action_type'"
            )
        ).scalar_one()


def test_the_audit_type_of_an_admins_restart_comes_and_goes_with_the_migration(migrated_db):
    db = migrated_db("0216")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "environment_session_daemons_restarted" not in _action_check(engine)
        command.upgrade(db.cfg, "0217")
        assert "'environment_session_daemons_restarted'" in _action_check(engine)
        assert "'service_daemons_restarted'" in _action_check(engine)
        command.downgrade(db.cfg, "0216")
        assert "environment_session_daemons_restarted" not in _action_check(engine)
        assert "'service_daemons_restarted'" in _action_check(engine)
    finally:
        engine.dispose()


def test_up_down_up_adds_a_nullable_column_and_the_check(migrated_db):
    db = migrated_db("0216")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            server = _environment(conn)
        command.upgrade(db.cfg, "0217")
        for table in TABLES:
            assert _columns(engine, table)["daemons"]["nullable"] is True
        with engine.connect() as conn:
            stored = conn.execute(
                T("SELECT daemons FROM execution_environments WHERE id = :s"), {"s": server}
            ).scalar_one()
            checks = (
                conn.execute(
                    T("SELECT conname FROM pg_constraint WHERE conname LIKE 'ck\\_%\\_daemons'")
                )
                .scalars()
                .all()
            )
        assert stored is None
        assert sorted(checks) == sorted(TABLES.values())
        command.downgrade(db.cfg, "0216")
        assert all("daemons" not in _columns(engine, t) for t in TABLES)
        command.upgrade(db.cfg, "0217")
        assert "daemons" in _columns(engine, "environment_builds")
    finally:
        engine.dispose()


def test_the_model_check_is_the_migrations():
    path = (
        Path(__file__).resolve().parents[2]
        / "db"
        / "migrations"
        / "versions"
        / "0217_workspace_daemons.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0217", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._CHECK == DAEMONS_CHECK


@pytest.mark.parametrize(
    ("daemons", "ok"),
    [
        (None, True),
        ([DAEMON], True),
        ([{**DAEMON, "name": f"d{i}"} for i in range(4)], True),
        ([], False),
        ([{**DAEMON, "name": f"d{i}"} for i in range(5)], False),
        ({"name": "browser"}, False),
    ],
)
def test_the_check_bounds_the_count_and_the_shape(migrated_db, daemons, ok):
    db = migrated_db("0217")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            server = _environment(conn)
        if ok:
            with engine.begin() as conn:
                _set(conn, server, daemons)
        else:
            with pytest.raises(IntegrityError), engine.begin() as conn:
                _set(conn, server, daemons)
    finally:
        engine.dispose()


def test_a_downgrade_refuses_while_a_workspace_declares_daemons(migrated_db):
    db = migrated_db("0217")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            server = _environment(conn)
            _set(conn, server, [DAEMON])
        with pytest.raises(RuntimeError, match="daemons"):
            command.downgrade(db.cfg, "0216")
        with engine.begin() as conn:
            conn.execute(T("UPDATE execution_environments SET daemons = NULL"))
        command.downgrade(db.cfg, "0216")
        assert "daemons" not in _columns(engine, "execution_environments")
    finally:
        engine.dispose()
