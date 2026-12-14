"""Migration 0186 - a service's threads per call. A real up / down / up on a fresh
schema: ``services.call_nproc`` (INTEGER NOT NULL, default 64, CHECK 64..512), every existing
service keeping 64. The downgrade refuses while any service has another value."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _columns(engine) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns("services")}


def _refused(engine, sql: str, params: dict) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params)
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _service(engine, name: str) -> uuid.UUID:
    sid = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, :n, 'service')"),
            {"i": sid, "n": name},
        )
        conn.execute(
            T("INSERT INTO services (id, runtime, source) VALUES (:i, 'python', '')"), {"i": sid}
        )
    return sid


def test_up_down_up_keeps_64_and_bounds_the_value(migrated_db):
    db = migrated_db("0185")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "call_nproc" not in _columns(engine)
        existing = _service(engine, "Before")

        command.upgrade(db.cfg, "0186")
        assert "call_nproc" in _columns(engine)
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT call_nproc FROM services WHERE id = :i"), {"i": existing}
                ).scalar_one()
                == 64
            )
        fresh = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 'F', 'service')"),
                {"i": fresh},
            )
        insert = (
            "INSERT INTO services (id, runtime, source, call_nproc) VALUES (:i, 'python', '', :n)"
        )
        assert _refused(engine, insert, {"i": fresh, "n": 63})
        assert _refused(engine, insert, {"i": fresh, "n": 513})
        assert not _refused(engine, insert, {"i": fresh, "n": 512})
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM services WHERE id = :i"), {"i": fresh})

        command.downgrade(db.cfg, "0185")
        assert "call_nproc" not in _columns(engine)
        command.upgrade(db.cfg, "0186")
        assert "call_nproc" in _columns(engine)
    finally:
        engine.dispose()


def test_downgrade_refuses_while_a_service_has_another_value(migrated_db):
    db = migrated_db("0186")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        sid = _service(engine, "Browser")
        with engine.begin() as conn:
            conn.execute(T("UPDATE services SET call_nproc = 256 WHERE id = :i"), {"i": sid})
        with pytest.raises(RuntimeError, match="0186"):
            command.downgrade(db.cfg, "0185")
        assert "call_nproc" in _columns(engine)
        with engine.begin() as conn:
            conn.execute(T("UPDATE services SET call_nproc = 64 WHERE id = :i"), {"i": sid})
        command.downgrade(db.cfg, "0185")
        assert "call_nproc" not in _columns(engine)
    finally:
        engine.dispose()
