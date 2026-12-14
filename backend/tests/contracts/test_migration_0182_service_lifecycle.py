"""Migration 0182 - a service's process lifecycle. A real up / down /
up on a fresh schema: ``services.lifecycle`` (``per_call`` | ``per_user``, NOT NULL, default
``per_call`` - an existing service, stdio MCP included, keeps ``per_call``), the three session
settings with their defaults and CHECKs (idle 60..86400, lifetime 300..86400, idle <= lifetime,
warm sessions 1..64), and the new admin action. The runtime rule (only a stdio service may be
``per_user``) is the service layer's, not a CHECK: the database accepts the value for any
runtime. The downgrade drops the columns and restores the admin-action CHECK."""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

from backend.db.constants import (
    ServiceRuntime,
)

T = sqlalchemy.text
COLUMNS = {"lifecycle", "session_idle_seconds", "session_max_lifetime_seconds", "max_warm_sessions"}


def _constraint(engine, name: str) -> str | None:
    with engine.connect() as conn:
        return conn.execute(
            T("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
            {"n": name},
        ).scalar_one_or_none()


def _columns(engine) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns("services")}


def _refused(engine, sql: str, params: dict | None = None) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params or {})
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _service(engine, runtime: str, npm: str = "{}") -> uuid.UUID:
    server_id = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, :n, 'service')"),
            {"i": server_id, "n": f"svc-{server_id}"},
        )
        conn.execute(
            T(
                "INSERT INTO services (id, runtime, npm_packages) "
                "VALUES (:i, :r, CAST(:npm AS text[]))"
            ),
            {"i": server_id, "r": runtime, "npm": npm},
        )
    return server_id


def test_up_down_up_existing_services_keep_per_call_and_the_checks_hold(migrated_db):
    db = migrated_db("0181")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert not COLUMNS & _columns(engine)
        before = _constraint(engine, "ck_audit_admin_actions_action_type")
        assert "service_session_ended" not in before
        stdio = _service(engine, ServiceRuntime.STDIO_MCP, npm="{pkg@1.0.0}")
        code = _service(engine, ServiceRuntime.PYTHON)

        command.upgrade(db.cfg, "0182")
        assert COLUMNS <= _columns(engine)
        assert "service_session_ended" in _constraint(engine, "ck_audit_admin_actions_action_type")
        with engine.begin() as conn:
            rows = conn.execute(
                T(
                    "SELECT id, lifecycle, session_idle_seconds, session_max_lifetime_seconds, "
                    "max_warm_sessions FROM services"
                )
            ).all()
        assert {r[0] for r in rows} == {stdio, code}
        assert all(tuple(r[1:]) == ("per_call", 600, 3600, 5) for r in rows)  # no behaviour change

        # The CHECKs: the value set, each range, idle within lifetime.
        sql = "UPDATE services SET {} WHERE id = :i"
        for assignment, refused in (
            ("lifecycle = 'per_conversation'", True),  # not a value yet
            ("lifecycle = 'warm'", True),
            ("lifecycle = 'per_user'", False),  # any runtime: the rule is the service layer's
            ("session_idle_seconds = 59", True),
            ("session_idle_seconds = 86401", True),
            ("session_max_lifetime_seconds = 299", True),
            ("session_max_lifetime_seconds = 86401", True),
            ("max_warm_sessions = 0", True),
            ("max_warm_sessions = 65", True),
            ("max_warm_sessions = 64", False),
            ("session_idle_seconds = 3601", True),  # over the lifetime (3600)
            ("session_idle_seconds = 60, session_max_lifetime_seconds = 300", False),
            ("session_idle_seconds = 301", True),
        ):
            assert _refused(engine, sql.format(assignment), {"i": code}) is refused, assignment

        command.downgrade(db.cfg, "0181")
        assert not COLUMNS & _columns(engine)
        assert "service_session_ended" not in _constraint(
            engine, "ck_audit_admin_actions_action_type"
        )
        for name in (
            "ck_services_lifecycle",
            "ck_services_session_idle",
            "ck_services_session_max_lifetime",
            "ck_services_max_warm_sessions",
            "ck_services_session_idle_within_lifetime",
        ):
            assert _constraint(engine, name) is None, name

        command.upgrade(db.cfg, "head")
        assert COLUMNS <= _columns(engine)
    finally:
        engine.dispose()
