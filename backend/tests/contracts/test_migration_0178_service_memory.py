"""Migration 0178 - a service's container memory. A real up / down / up on a
fresh schema: ``services.memory_mib`` (NOT NULL, default 2048, CHECK 1024..16384) backfilled so
no existing service loses capacity - the smallest value that gives each of its concurrent calls
the 320 MiB floor after the 160 MiB of tmpfs, rounded up to 64 MiB, never below 2048, capped at
16384 - and the concurrency column's server default moving from 8 to 5. The downgrade drops the
column and its CHECK and restores the old default."""

from __future__ import annotations

import logging
import uuid

import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _refused(engine, sql: str, **params) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params)
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def test_up_down_up_backfills_memory_so_no_service_loses_capacity(migrated_db):
    db = migrated_db("0177")
    engine = sqlalchemy.create_engine(db.sync_url)
    by_calls = {1: uuid.uuid4(), 5: uuid.uuid4(), 8: uuid.uuid4(), 64: uuid.uuid4()}

    def columns() -> set[str]:
        return {c["name"] for c in sqlalchemy.inspect(engine).get_columns("services")}

    def default_of(column: str) -> str:
        with engine.begin() as conn:
            return conn.execute(
                T(
                    "SELECT column_default FROM information_schema.columns "
                    "WHERE table_name = 'services' AND column_name = :c"
                ),
                {"c": column},
            ).scalar_one()

    def memories() -> dict[int, int]:
        with engine.begin() as conn:
            rows = conn.execute(T("SELECT max_concurrent_calls, memory_mib FROM services")).all()
        return dict(rows)

    try:
        assert "memory_mib" not in columns()
        assert default_of("max_concurrent_calls") == "8"
        with engine.begin() as conn:
            for calls, sid in by_calls.items():
                conn.execute(
                    T(
                        "INSERT INTO mcp_servers (id, display_name, kind) "
                        "VALUES (:i, :n, 'service')"
                    ),
                    {"i": sid, "n": f"Calls {calls}"},
                )
                conn.execute(
                    T(
                        "INSERT INTO services (id, runtime, source, max_concurrent_calls) "
                        "VALUES (:i, 'python', '', :c)"
                    ),
                    {"i": sid, "c": calls},
                )

        seen: list[str] = []

        class Collect(logging.Handler):
            def emit(self, record):
                seen.append(record.getMessage())

        migration_log = logging.getLogger("alembic.runtime.migration")
        handler = Collect(level=logging.INFO)
        old_level = migration_log.level
        migration_log.setLevel(logging.INFO)
        migration_log.addHandler(handler)
        try:
            command.upgrade(db.cfg, "0178")
        finally:
            migration_log.removeHandler(handler)
            migration_log.setLevel(old_level)
        assert "memory_mib" in columns()
        assert default_of("max_concurrent_calls") == "5"
        assert default_of("memory_mib") == "2048"
        # 1 and 5 calls already fit in 2048 (5 * 320 + 160 = 1760); 8 needs 2720 -> 2752 (next
        # 64); 64 needs 20640, capped at 16384 (the runtime clamp and the page warning remain).
        assert memories() == {1: 2048, 5: 2048, 8: 2752, 64: 16384}
        # Each raised service is printed with its id, name and both values.
        raised = [m for m in seen if "memory_mib" in m]
        assert any(
            str(by_calls[8]) in m and "Calls 8" in m and "2048" in m and "2752" in m for m in raised
        ), raised
        assert any(str(by_calls[64]) in m and "16384" in m for m in raised), raised
        assert not any(str(by_calls[5]) in m for m in raised), "an unchanged service is not listed"

        # The bounds are a CHECK.
        fresh = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO mcp_servers (id, display_name, kind) "
                    "VALUES (:i, 'Fresh', 'service')"
                ),
                {"i": fresh},
            )
        insert = (
            "INSERT INTO services (id, runtime, source, memory_mib) VALUES (:i, 'python', '', :m)"
        )
        assert _refused(engine, insert, i=fresh, m=1023)
        assert _refused(engine, insert, i=fresh, m=16385)
        assert not _refused(engine, insert, i=fresh, m=1024)
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM services WHERE id = :i"), {"i": fresh})
            conn.execute(
                T("INSERT INTO services (id, runtime, source) VALUES (:i, 'python', '')"),
                {"i": fresh},
            )
            assert conn.execute(
                T("SELECT memory_mib, max_concurrent_calls FROM services WHERE id = :i"),
                {"i": fresh},
            ).one() == (2048, 5)

        command.downgrade(db.cfg, "0177")
        assert "memory_mib" not in columns()
        assert default_of("max_concurrent_calls") == "8"
        with engine.begin() as conn:
            assert conn.execute(T("SELECT count(*) FROM services")).scalar_one() == 5

        command.upgrade(db.cfg, "0178")
        # The backfill runs again on the re-upgrade (the services are still there).
        assert memories()[8] == 2752 and memories()[64] == 16384
    finally:
        engine.dispose()
