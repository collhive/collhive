"""Migration 0203 - a service's persistent data folder. ``services.storage_enabled`` (BOOLEAN NOT
NULL, default false) and ``services.storage_size_mb`` (INTEGER NOT NULL, default 512, CHECK
16..10240): every existing service keeps no folder. The downgrade refuses while any service has
its folder on."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _columns(engine) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns("services")}


def _new_server(engine, name: str) -> uuid.UUID:
    sid = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, :n, 'service')"),
            {"i": sid, "n": name},
        )
    return sid


def _insert_service(engine, sid: uuid.UUID, **columns) -> None:
    names = ", ".join(["id", "runtime", "source", *columns])
    values = ", ".join([":i", "'python'", "''", *(f":{c}" for c in columns)])
    with engine.begin() as conn:
        conn.execute(T(f"INSERT INTO services ({names}) VALUES ({values})"), {"i": sid, **columns})


def _refused(engine, sid: uuid.UUID, size: int) -> bool:
    try:
        _insert_service(engine, sid, storage_size_mb=size)
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def test_up_down_up_keeps_no_folder_and_bounds_the_size(migrated_db):
    db = migrated_db("0202")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert not {"storage_enabled", "storage_size_mb"} & _columns(engine)
        existing = _new_server(engine, "Before")
        _insert_service(engine, existing)

        command.upgrade(db.cfg, "0203")
        assert {"storage_enabled", "storage_size_mb"} <= _columns(engine)
        with engine.begin() as conn:
            row = conn.execute(
                T("SELECT storage_enabled, storage_size_mb FROM services WHERE id = :i"),
                {"i": existing},
            ).one()
        assert (row.storage_enabled, row.storage_size_mb) == (False, 512)

        fresh = _new_server(engine, "Fresh")
        assert _refused(engine, fresh, 15)
        assert _refused(engine, fresh, 10241)
        assert not _refused(engine, fresh, 10240)
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM services WHERE id = :i"), {"i": fresh})

        command.downgrade(db.cfg, "0202")
        assert not {"storage_enabled", "storage_size_mb"} & _columns(engine)
        command.upgrade(db.cfg, "0203")
        assert {"storage_enabled", "storage_size_mb"} <= _columns(engine)
    finally:
        engine.dispose()


def test_downgrade_refuses_while_a_service_has_its_folder_on(migrated_db):
    db = migrated_db("0203")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        on = _new_server(engine, "Keeps data")
        _insert_service(engine, on, storage_enabled=True, storage_size_mb=64)
        with pytest.raises(RuntimeError, match="data folder"):
            command.downgrade(db.cfg, "0202")
        with engine.begin() as conn:
            conn.execute(T("UPDATE services SET storage_enabled = false"))
        command.downgrade(db.cfg, "0202")
        assert not {"storage_enabled", "storage_size_mb"} & _columns(engine)
    finally:
        engine.dispose()
