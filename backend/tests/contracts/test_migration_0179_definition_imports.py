"""Migration 0179 - definition imports.

Fresh schema, the assigned test database, a real up / down / up: the provenance
table (kind CHECK, files must be an array, FK cascades and SET NULLs, the source
nullable), the admin-action CHECK accepting ``definition_imported`` (and refusing
it before), and the enum <-> CHECK parity.
"""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

from backend.db.constants import (
    AdminActionType,
    DefinitionKind,
)

T = sqlalchemy.text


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


_INSERT = (
    "INSERT INTO definition_imports (id, server_id, kind, definition_id, definition_version, "
    "files) VALUES (:i, :s, :k, 'smb-share', '1.0.0', CAST(:f AS jsonb))"
)


def test_up_down_up(migrated_db):
    db = migrated_db("0178")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "definition_imports" not in _tables(engine)
        assert "definition_imported" not in _constraint(
            engine, "ck_audit_admin_actions_action_type"
        )

        command.upgrade(db.cfg, "0179")
        assert "definition_imports" in _tables(engine)
        assert "definition_imported" in _constraint(engine, "ck_audit_admin_actions_action_type")

        server_id = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 's', 'builtin')"),
                {"i": server_id},
            )
        ok = {"i": uuid.uuid4(), "s": server_id, "k": "service", "f": "[]"}
        assert not _refused(engine, _INSERT, ok)
        assert _refused(engine, _INSERT, {**ok, "i": uuid.uuid4(), "k": "skill"})
        assert _refused(engine, _INSERT, {**ok, "i": uuid.uuid4(), "f": "{}"})
        assert _refused(engine, _INSERT, {**ok, "i": uuid.uuid4(), "s": uuid.uuid4()})
        with engine.connect() as conn:
            row = conn.execute(
                T("SELECT source, imported_by, imported_at FROM definition_imports")
            ).one()
        assert row[0] is None and row[1] is None and row[2] is not None

        command.downgrade(db.cfg, "0178")
        assert "definition_imports" not in _tables(engine)
        assert "definition_imported" not in _constraint(
            engine, "ck_audit_admin_actions_action_type"
        )

        command.upgrade(db.cfg, "head")
        assert "definition_imports" in _tables(engine)
    finally:
        engine.dispose()


def test_cascade_with_the_server_and_set_null_on_user_and_revision(migrated_db):
    db = migrated_db("head")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        server_id, user_id = uuid.uuid4(), uuid.uuid4()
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
                    _INSERT.replace("files)", "files, imported_by)").replace(
                        "AS jsonb))", "AS jsonb), :u)"
                    )
                ),
                {"i": uuid.uuid4(), "s": server_id, "k": "workspace", "f": "[]", "u": user_id},
            )
            conn.execute(T("DELETE FROM users WHERE id = :i"), {"i": user_id})
            assert (
                conn.execute(T("SELECT imported_by FROM definition_imports")).scalar_one() is None
            )
            conn.execute(T("DELETE FROM mcp_servers WHERE id = :i"), {"i": server_id})
            assert conn.execute(T("SELECT count(*) FROM definition_imports")).scalar_one() == 0
    finally:
        engine.dispose()


def test_enum_parity_with_the_checks(migrated_db):
    db = migrated_db("head")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        kind = _constraint(engine, "ck_definition_imports_kind")
        admin = _constraint(engine, "ck_audit_admin_actions_action_type")
        for member in DefinitionKind:
            assert f"'{member.value}'" in kind
        assert kind.count("'") // 2 == len(DefinitionKind)
        for member in AdminActionType:
            assert f"'{member.value}'" in admin
    finally:
        engine.dispose()
