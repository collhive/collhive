"""Migration 0222 - definition settings.

A real up / down / up on a private database: the nullable ``settings`` column on the four
definition tables (an existing workspace and service keep NULL: no settings, so no hash moves),
its CHECK (a list of 1 to 32 entries), the three new tables, the four new audit action types, and
a downgrade that refuses while a definition declares settings.
"""

from __future__ import annotations

import pytest
import sqlalchemy
from alembic import command
from sqlalchemy.exc import IntegrityError

T = sqlalchemy.text
TABLES = ("execution_environments", "environment_builds", "services", "service_revisions")
NEW = ("definition_setting_values", "definition_setting_notices", "environment_secrets")


def _columns(engine, table: str) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}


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


def test_up_down_up(migrated_db):
    db = migrated_db("0221")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            server = _environment(conn)
        for table in TABLES:
            assert "settings" not in _columns(engine, table)

        command.upgrade(db.cfg, "0222")
        for table in TABLES:
            assert "settings" in _columns(engine, table)
        tables = set(sqlalchemy.inspect(engine).get_table_names())
        assert set(NEW) <= tables
        with engine.connect() as conn:
            assert (
                conn.execute(
                    T("SELECT settings FROM execution_environments WHERE id = :s"), {"s": server}
                ).scalar_one()
                is None
            )

        command.downgrade(db.cfg, "0221")
        assert not set(NEW) & set(sqlalchemy.inspect(engine).get_table_names())
        for table in TABLES:
            assert "settings" not in _columns(engine, table)

        command.upgrade(db.cfg, "0222")
        assert set(NEW) <= set(sqlalchemy.inspect(engine).get_table_names())
    finally:
        engine.dispose()


@pytest.mark.parametrize("settings", ["[]", "'{}'::jsonb", "to_jsonb(1)"])
def test_the_check_refuses_an_empty_list_and_a_non_list(migrated_db, settings):
    db = migrated_db("0222")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            server = _environment(conn)
        value = settings if settings.startswith(("'", "to_")) else f"'{settings}'::jsonb"
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(
                T(f"UPDATE execution_environments SET settings = {value} WHERE id = :s"),
                {"s": server},
            )
    finally:
        engine.dispose()


def test_the_downgrade_refuses_while_a_workspace_declares_settings(migrated_db):
    db = migrated_db("0222")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            server = _environment(conn)
            conn.execute(
                T("UPDATE execution_environments SET settings = CAST(:v AS jsonb) WHERE id = :s"),
                {
                    "v": '[{"name":"A","label":"A","type":"boolean","default":false}]',
                    "s": server,
                },
            )
        with pytest.raises(RuntimeError, match="declares settings"):
            command.downgrade(db.cfg, "0221")
        with engine.begin() as conn:
            conn.execute(T("UPDATE execution_environments SET settings = NULL"))
        command.downgrade(db.cfg, "0221")
    finally:
        engine.dispose()


def test_the_new_audit_actions_are_allowed(migrated_db):
    db = migrated_db("0222")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            admin = conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, role, auth_source, active) "
                    "VALUES (gen_random_uuid(), 'a@t.local', 'A', 'admin', 'local', true) "
                    "RETURNING id"
                )
            ).scalar_one()
        for action in (
            "environment_secret_set",
            "environment_secret_cleared",
            "definition_setting_changed",
            "definition_setting_reset",
        ):
            with engine.begin() as conn:
                conn.execute(
                    T(
                        "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
                        "VALUES (gen_random_uuid(), :u, :a, 'confirmed')"
                    ),
                    {"u": admin, "a": action},
                )
    finally:
        engine.dispose()
