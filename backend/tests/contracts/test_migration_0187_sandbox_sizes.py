"""Migration 0187 - the size of a sandbox, per runner. A real up / down / up
on a fresh schema: the six runner size columns with today's values (the memory maximum raised to
the largest service memory), the bounds, the nullable record columns, and the downgrade refusals."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text

RUNNER_COLUMNS = {
    "default_cpus",
    "default_memory_mib",
    "default_work_mib",
    "max_cpus",
    "max_memory_mib",
    "max_work_mib",
    "host_cpus",
    "host_memory_mib",
}


def _columns(engine, table: str) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}


def _refused(engine, sql: str, params: dict | None = None) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params or {})
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _runner(engine, name: str) -> uuid.UUID:
    rid = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T(
                "INSERT INTO sandbox_runners (id, display_name, base_url, is_default) "
                "VALUES (:i, :n, 'http://r:8100', false)"
            ),
            {"i": rid, "n": name},
        )
    return rid


def _service(engine, name: str, memory_mib: int) -> uuid.UUID:
    sid = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, :n, 'service')"),
            {"i": sid, "n": name},
        )
        conn.execute(
            T(
                "INSERT INTO services (id, runtime, source, memory_mib) "
                "VALUES (:i, 'python', '', :m)"
            ),
            {"i": sid, "m": memory_mib},
        )
    return sid


def test_up_down_up_keeps_todays_sizes_and_raises_the_memory_maximum(migrated_db):
    db = migrated_db("0186")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert not RUNNER_COLUMNS & _columns(engine, "sandbox_runners")
        small = _runner(engine, "Before")
        _service(engine, "Small", 1024)
        _service(engine, "Big", 16384)

        command.upgrade(db.cfg, "0187")
        assert RUNNER_COLUMNS <= _columns(engine, "sandbox_runners")
        with engine.begin() as conn:
            row = conn.execute(
                T(
                    "SELECT default_cpus, default_memory_mib, default_work_mib, max_cpus, "
                    "max_memory_mib, max_work_mib, host_cpus, host_memory_mib "
                    "FROM sandbox_runners WHERE id = :i"
                ),
                {"i": small},
            ).one()
        # Today's sizes, the memory maximum raised to the largest service memory.
        assert tuple(row) == (1, 2048, 1024, 1, 16384, 1024, None, None)
        assert {"cpus", "memory_mib", "work_mib"} <= _columns(engine, "execution_environments")
        assert {"cpus", "memory_mib", "work_mib"} <= _columns(engine, "environment_sessions")
        assert "cpus" in _columns(engine, "services")

        # A runner made afterwards (nothing to raise it for) has today's, 2048, maximum.
        after = _runner(engine, "After")
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT max_memory_mib FROM sandbox_runners WHERE id = :i"), {"i": after}
                ).scalar_one()
                == 2048
            )

        command.downgrade(db.cfg, "0186")
        assert not RUNNER_COLUMNS & _columns(engine, "sandbox_runners")
        assert "cpus" not in _columns(engine, "services")
        command.upgrade(db.cfg, "0187")
        assert RUNNER_COLUMNS <= _columns(engine, "sandbox_runners")
    finally:
        engine.dispose()


def test_with_no_service_the_memory_maximum_stays_at_todays_size(migrated_db):
    db = migrated_db("0186")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        runner = _runner(engine, "Only")
        command.upgrade(db.cfg, "0187")
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT max_memory_mib FROM sandbox_runners WHERE id = :i"), {"i": runner}
                ).scalar_one()
                == 2048
            )
    finally:
        engine.dispose()


def test_the_bounds_and_default_within_maximum_are_checked(migrated_db):
    db = migrated_db("0187")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        runner = _runner(engine, "R")
        bad = (
            "UPDATE sandbox_runners SET {col} = {value} WHERE id = :i",
            [
                ("max_cpus", 65),
                ("max_cpus", 0),
                ("max_memory_mib", 1023),
                ("max_memory_mib", 262145),
                ("max_work_mib", 255),
                ("max_work_mib", 65537),
                ("default_cpus", 2),  # above its maximum (1)
                ("default_memory_mib", 4096),  # above its maximum (2048)
                ("default_work_mib", 2048),  # above its maximum (1024)
                ("host_cpus", 0),
            ],
        )
        for col, value in bad[1]:
            assert _refused(engine, bad[0].format(col=col, value=value), {"i": runner}), (
                col,
                value,
            )
        assert not _refused(
            engine,
            "UPDATE sandbox_runners SET max_cpus = 64, default_cpus = 64 WHERE id = :i",
            {"i": runner},
        )
        # Records: NULL or in range, on all four tables.
        sid = _service(engine, "S", 1024)
        for value, refused in ((0, True), (65, True), (64, False), (1, False)):
            assert (
                _refused(engine, f"UPDATE services SET cpus = {value} WHERE id = :i", {"i": sid})
                is refused
            )
        eid = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO mcp_servers (id, display_name, kind) "
                    "VALUES (:i, 'E', 'environment')"
                ),
                {"i": eid},
            )
            conn.execute(T("INSERT INTO execution_environments (id) VALUES (:i)"), {"i": eid})
        for col, value, refused in (
            ("cpus", 65, True),
            ("memory_mib", 1023, True),
            ("work_mib", 255, True),
            ("work_mib", 65536, False),
            ("memory_mib", 262144, False),
        ):
            sql = f"UPDATE execution_environments SET {col} = {value} WHERE id = :i"
            assert _refused(engine, sql, {"i": eid}) is refused, (col, value)
    finally:
        engine.dispose()


def test_downgrade_refuses_while_a_record_sets_a_size_or_a_runner_differs(migrated_db):
    db = migrated_db("0187")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        sid = _service(engine, "Render", 1024)
        with engine.begin() as conn:
            conn.execute(T("UPDATE services SET cpus = 2 WHERE id = :i"), {"i": sid})
        with pytest.raises(RuntimeError, match="0187"):
            command.downgrade(db.cfg, "0186")
        with engine.begin() as conn:
            conn.execute(T("UPDATE services SET cpus = NULL WHERE id = :i"), {"i": sid})

        runner = _runner(engine, "Big")
        with engine.begin() as conn:
            conn.execute(T("UPDATE sandbox_runners SET max_cpus = 8 WHERE id = :i"), {"i": runner})
        with pytest.raises(RuntimeError, match="0187"):
            command.downgrade(db.cfg, "0186")
        with engine.begin() as conn:
            conn.execute(T("UPDATE sandbox_runners SET max_cpus = 1 WHERE id = :i"), {"i": runner})
        command.downgrade(db.cfg, "0186")
        assert "cpus" not in _columns(engine, "services")
    finally:
        engine.dispose()
