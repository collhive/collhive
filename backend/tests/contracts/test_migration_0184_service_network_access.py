"""Migration 0184 - a service's network access. A real up / down / up on a fresh
schema: ``services.network_access`` (``none`` | ``allowlist`` | ``public_web``, NOT NULL, CHECK),
backfilled ``allowlist`` where the allowlist has entries and ``none`` where it is empty (nothing
about an existing service changes). The allowlist-versus-access pairing is the service layer's
rule, not a CHECK. The downgrade refuses while any service is ``public_web``."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _columns(engine) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns("services")}


def _constraint(engine, name: str) -> str | None:
    with engine.connect() as conn:
        return conn.execute(
            T("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
            {"n": name},
        ).scalar_one_or_none()


def _refused(engine, sql: str, params: dict) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params)
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _service(engine, allowlist: str = "{}") -> uuid.UUID:
    server_id = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, :n, 'service')"),
            {"i": server_id, "n": f"svc-{server_id}"},
        )
        conn.execute(
            T(
                "INSERT INTO services (id, runtime, network_allowlist) "
                "VALUES (:i, 'python', CAST(:a AS text[]))"
            ),
            {"i": server_id, "a": allowlist},
        )
    return server_id


def test_up_down_up_backfills_and_the_downgrade_refuses_public_web(migrated_db):
    db = migrated_db("0183")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "network_access" not in _columns(engine)
        listed = _service(engine, "{example.com,*.corp.test:8443}")
        closed = _service(engine)

        command.upgrade(db.cfg, "0184")
        assert "network_access" in _columns(engine)
        with engine.begin() as conn:
            got = dict(conn.execute(T("SELECT id, network_access FROM services")).all())
        assert got == {listed: "allowlist", closed: "none"}

        sql = "UPDATE services SET network_access = :v WHERE id = :i"
        for value, refused in (
            ("public_web", False),
            ("allowlist", False),
            ("none", False),
            ("anywhere", True),
            ("", True),
        ):
            assert _refused(engine, sql, {"v": value, "i": closed}) is refused, value
        with engine.begin() as conn:  # NOT NULL
            conn.execute(T("UPDATE services SET network_access = 'none'"))
        assert _refused(engine, sql, {"v": None, "i": closed})

        with engine.begin() as conn:
            conn.execute(
                T("UPDATE services SET network_access = 'public_web' WHERE id = :i"), {"i": closed}
            )
        with pytest.raises(RuntimeError, match="public_web"):
            command.downgrade(db.cfg, "0183")
        assert "network_access" in _columns(engine)  # nothing was dropped

        with engine.begin() as conn:
            conn.execute(
                T("UPDATE services SET network_access = 'none' WHERE id = :i"), {"i": closed}
            )
        command.downgrade(db.cfg, "0183")
        assert "network_access" not in _columns(engine)
        assert _constraint(engine, "ck_services_network_access") is None

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            got = dict(conn.execute(T("SELECT id, network_access FROM services")).all())
        assert got == {listed: "allowlist", closed: "none"}
    finally:
        engine.dispose()
