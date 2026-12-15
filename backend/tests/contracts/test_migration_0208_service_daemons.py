"""Migration 0208 - service daemons. ``services.daemons`` (JSONB, NULL: none): every existing
service keeps none. The downgrade refuses while any service declares daemons."""

from __future__ import annotations

import json
import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _columns(engine) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns("services")}


def _new_service(engine, name: str, **columns) -> uuid.UUID:
    sid = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, :n, 'service')"),
            {"i": sid, "n": name},
        )
        names = ", ".join(["id", "runtime", "source", *columns])
        values = ", ".join([":i", "'python'", "''", *(f":{c}" for c in columns)])
        conn.execute(T(f"INSERT INTO services ({names}) VALUES ({values})"), {"i": sid, **columns})
    return sid


def test_up_down_up_keeps_no_daemons_for_existing_services(migrated_db):
    db = migrated_db("0207")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "daemons" not in _columns(engine)
        existing = _new_service(engine, "Before")

        command.upgrade(db.cfg, "0208")
        assert "daemons" in _columns(engine)
        with engine.begin() as conn:
            row = conn.execute(T("SELECT daemons FROM services WHERE id = :i"), {"i": existing})
            assert row.scalar_one() is None

        command.downgrade(db.cfg, "0207")
        assert "daemons" not in _columns(engine)
        command.upgrade(db.cfg, "0208")
        assert "daemons" in _columns(engine)
    finally:
        engine.dispose()


def test_downgrade_refuses_while_a_service_declares_daemons(migrated_db):
    db = migrated_db("0208")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        spec = json.dumps([{"name": "a", "command": ["run"]}])
        _new_service(engine, "Has daemons", daemons=spec)
        with pytest.raises(RuntimeError, match="daemons"):
            command.downgrade(db.cfg, "0207")
        with engine.begin() as conn:
            conn.execute(T("UPDATE services SET daemons = NULL"))
        command.downgrade(db.cfg, "0207")
        assert "daemons" not in _columns(engine)
    finally:
        engine.dispose()
