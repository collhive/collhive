"""Migration 0181 - existing stdio MCP servers as services.

Fresh schema, the assigned test database, a real up / down / up: ``stdio_mcp`` accepted by
the runtime CHECKs of services and revisions (refused before), a pip / npm package list
allowed for it, ``environment_builds.mcp_program``, the ``service_tool_settings`` table
(PK, CASCADE, the hints CHECK, the name CHECK, defaults) and the two new admin actions. The
downgrade refuses while a stdio service exists. Enum <-> CHECK parity is
``test_enum_check_parity``.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

from backend.db.constants import (
    ServiceRuntime,
)

T = sqlalchemy.text

NEW_ACTIONS = ("service_tool_settings_updated", "service_tools_read")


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


def _service(engine, runtime: str, pip: str = "{}", npm: str = "{}") -> uuid.UUID:
    server_id = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, :n, 'service')"),
            {"i": server_id, "n": f"svc-{server_id}"},
        )
        conn.execute(
            T(
                "INSERT INTO services (id, runtime, pip_packages, npm_packages) "
                "VALUES (:i, :r, CAST(:pip AS text[]), CAST(:npm AS text[]))"
            ),
            {"i": server_id, "r": runtime, "pip": pip, "npm": npm},
        )
    return server_id


def test_up_down_up(migrated_db):
    db = migrated_db("0180")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "service_tool_settings" not in _tables(engine)
        assert "mcp_program" not in _columns(engine, "environment_builds")
        assert (
            _refused(
                engine,
                "INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 'x', 'service')",
                {"i": uuid.uuid4()},
            )
            is False
        )
        before = _constraint(engine, "ck_audit_admin_actions_action_type")
        assert all(a not in before for a in NEW_ACTIONS)
        assert "stdio_mcp" not in _constraint(engine, "ck_services_runtime")

        command.upgrade(db.cfg, "0181")
        assert "service_tool_settings" in _tables(engine)
        assert "mcp_program" in _columns(engine, "environment_builds")
        after = _constraint(engine, "ck_audit_admin_actions_action_type")
        assert all(a in after for a in NEW_ACTIONS)
        assert "stdio_mcp" in _constraint(engine, "ck_services_runtime")
        assert "stdio_mcp" in _constraint(engine, "ck_service_revisions_runtime")

        # A stdio service blocks the downgrade; once gone it works.
        stdio = _service(engine, ServiceRuntime.STDIO_MCP, npm="{pkg@1.0.0}")
        with pytest.raises(Exception, match="stdio_mcp"):
            command.downgrade(db.cfg, "0180")
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM mcp_servers WHERE id = :i"), {"i": stdio})

        command.downgrade(db.cfg, "0180")
        assert "service_tool_settings" not in _tables(engine)
        assert "mcp_program" not in _columns(engine, "environment_builds")
        assert all(
            a not in _constraint(engine, "ck_audit_admin_actions_action_type") for a in NEW_ACTIONS
        )
        assert "stdio_mcp" not in _constraint(engine, "ck_services_runtime")

        command.upgrade(db.cfg, "head")
        assert "service_tool_settings" in _tables(engine)
    finally:
        engine.dispose()


def test_runtime_and_package_checks(migrated_db):
    db = migrated_db("head")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        _service(engine, "python", pip="{pandas==2.2.3}")
        _service(engine, "node", npm="{lodash@4.17.21}")
        _service(engine, "stdio_mcp", pip="{mcp-server-time==2025.7.1}")
        _service(engine, "stdio_mcp", npm="{@scope/name@1.2.3}")
        _service(engine, "stdio_mcp")
        # A package list stays refused for the wrong runtime, and a bad runtime is refused.
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _service(engine, "node", pip="{pandas==2.2.3}")
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _service(engine, "python", npm="{lodash@4.17.21}")
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _service(engine, "ruby")
    finally:
        engine.dispose()


def test_tool_settings_table(migrated_db):
    db = migrated_db("head")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        service_id = _service(engine, "stdio_mcp", npm="{pkg@1.0.0}")
        insert = (
            "INSERT INTO service_tool_settings (service_id, tool_name, enabled, read_only, "
            "destructive) VALUES (:s, :n, :e, :r, :d)"
        )
        with engine.begin() as conn:
            conn.execute(
                T("INSERT INTO service_tool_settings (service_id, tool_name) VALUES (:s, 'echo')"),
                {"s": service_id},
            )
            row = conn.execute(
                T(
                    "SELECT enabled, read_only, destructive, updated_at, updated_by "
                    "FROM service_tool_settings"
                )
            ).one()
        assert row[0] is True and row[1] is None and row[2] is None
        assert row[3] is not None and row[4] is None
        base = {"s": service_id, "e": True}
        # The PK is (service, tool); the name is a tool name; both hints cannot be true.
        assert _refused(engine, insert, {**base, "n": "echo", "r": None, "d": None})
        assert _refused(engine, insert, {**base, "n": "bad name", "r": None, "d": None})
        assert _refused(engine, insert, {**base, "n": "both", "r": True, "d": True})
        assert not _refused(engine, insert, {**base, "n": "getTinyImage", "r": None, "d": None})
        assert not _refused(engine, insert, {**base, "n": "get-tiny-image", "r": None, "d": None})
        assert _refused(engine, insert, {**base, "n": "a" * 65, "r": None, "d": None})
        described = (
            "INSERT INTO service_tool_settings (service_id, tool_name, description) "
            "VALUES (:s, :n, :d)"
        )
        assert not _refused(engine, described, {"s": service_id, "n": "d1", "d": "x" * 8000})
        assert _refused(engine, described, {"s": service_id, "n": "d2", "d": "x" * 8001})
        assert _refused(engine, described, {"s": service_id, "n": "d3", "d": "   "})
        assert not _refused(engine, insert, {**base, "n": "ro", "r": True, "d": False})
        assert not _refused(engine, insert, {**base, "n": "dest", "r": None, "d": True})
        # Deleting the service takes its settings along.
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM mcp_servers WHERE id = :i"), {"i": service_id})
            count = conn.execute(T("SELECT count(*) FROM service_tool_settings")).scalar_one()
        assert count == 0
    finally:
        engine.dispose()
