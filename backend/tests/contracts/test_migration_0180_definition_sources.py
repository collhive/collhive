"""Migration 0180 - definition sources.

Fresh schema, the assigned test database, a real up / down / up: the sources table (name
unique case-insensitively, token BYTEA nullable, enabled default, catalogue columns, user FKs
SET NULL), ``definition_imports.source_id`` (SET NULL when the source is deleted) and
``action`` (CHECK, default ``import``), the admin-action CHECK accepting the six new actions
(and refusing them before), and the enum <-> CHECK parity.
"""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

from backend.db.constants import (
    AdminActionType,
    DefinitionImportAction,
)

T = sqlalchemy.text

NEW_ACTIONS = (
    "definition_source_created",
    "definition_source_updated",
    "definition_source_deleted",
    "definition_source_token_set",
    "definition_source_token_cleared",
    "definition_updated",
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


_SOURCE = (
    "INSERT INTO definition_sources (id, display_name, base_url) VALUES (:i, :n, 'https://x.test/')"
)
_IMPORT = (
    "INSERT INTO definition_imports (id, server_id, kind, definition_id, definition_version, "
    "files, source_id, action) VALUES (:i, :s, 'service', 'smb', '1.0.0', CAST('[]' AS jsonb), "
    ":src, :a)"
)


def test_up_down_up(migrated_db):
    db = migrated_db("0179")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "definition_sources" not in _tables(engine)
        assert "action" not in _columns(engine, "definition_imports")
        before = _constraint(engine, "ck_audit_admin_actions_action_type")
        assert all(a not in before for a in NEW_ACTIONS)

        command.upgrade(db.cfg, "0180")
        assert "definition_sources" in _tables(engine)
        assert {"source_id", "action"} <= _columns(engine, "definition_imports")
        after = _constraint(engine, "ck_audit_admin_actions_action_type")
        assert all(a in after for a in NEW_ACTIONS)

        with engine.begin() as conn:
            conn.execute(T(_SOURCE), {"i": uuid.uuid4(), "n": "Acme"})
            row = conn.execute(
                T("SELECT enabled, token, catalog, fetched_at, fetch_error FROM definition_sources")
            ).one()
        assert row[0] is True and row[1:] == (None, None, None, None)
        # Unique case-insensitively.
        assert _refused(engine, _SOURCE, {"i": uuid.uuid4(), "n": "ACME"})
        assert not _refused(engine, _SOURCE, {"i": uuid.uuid4(), "n": "Other"})

        command.downgrade(db.cfg, "0179")
        assert "definition_sources" not in _tables(engine)
        assert "action" not in _columns(engine, "definition_imports")
        assert all(
            a not in _constraint(engine, "ck_audit_admin_actions_action_type") for a in NEW_ACTIONS
        )

        command.upgrade(db.cfg, "head")
        assert "definition_sources" in _tables(engine)
    finally:
        engine.dispose()


def test_import_columns_and_fks(migrated_db):
    db = migrated_db("head")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        server_id, source_id, user_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:i, 'a@t.com', 'u', 'sub', 'user')"
                ),
                {"i": user_id},
            )
            conn.execute(
                T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 's', 'builtin')"),
                {"i": server_id},
            )
            conn.execute(
                T(
                    "INSERT INTO definition_sources (id, display_name, base_url, created_by) "
                    "VALUES (:i, 'Src', 'https://x.test/', :u)"
                ),
                {"i": source_id, "u": user_id},
            )
        ok = {"i": uuid.uuid4(), "s": server_id, "src": source_id, "a": "update"}
        assert not _refused(engine, _IMPORT, ok)
        assert _refused(engine, _IMPORT, {**ok, "i": uuid.uuid4(), "a": "reinstall"})
        assert _refused(engine, _IMPORT, {**ok, "i": uuid.uuid4(), "src": uuid.uuid4()})
        with engine.begin() as conn:
            # The default action is "import"; a file import has no source.
            conn.execute(
                T(
                    "INSERT INTO definition_imports (id, server_id, kind, definition_id, "
                    "definition_version, files) VALUES (:i, :s, 'service', 'x', '1.0.0', "
                    "CAST('[]' AS jsonb))"
                ),
                {"i": uuid.uuid4(), "s": server_id},
            )
            actions = conn.execute(
                T("SELECT action FROM definition_imports WHERE source_id IS NULL")
            ).scalar_one()
            assert actions == "import"
            # Deleting the user sets created_by NULL; deleting the source sets source_id NULL.
            conn.execute(T("DELETE FROM users WHERE id = :i"), {"i": user_id})
            assert conn.execute(T("SELECT created_by FROM definition_sources")).scalar_one() is None
            conn.execute(T("DELETE FROM definition_sources WHERE id = :i"), {"i": source_id})
            assert (
                conn.execute(
                    T("SELECT count(*) FROM definition_imports WHERE source_id IS NOT NULL")
                ).scalar_one()
                == 0
            )
            assert conn.execute(T("SELECT count(*) FROM definition_imports")).scalar_one() == 2
    finally:
        engine.dispose()


def test_enum_parity_with_the_checks(migrated_db):
    db = migrated_db("head")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        action = _constraint(engine, "ck_definition_imports_action")
        admin = _constraint(engine, "ck_audit_admin_actions_action_type")
        for member in DefinitionImportAction:
            assert f"'{member.value}'" in action
        assert action.count("'") // 2 == len(DefinitionImportAction)
        for member in AdminActionType:
            assert f"'{member.value}'" in admin
    finally:
        engine.dispose()
