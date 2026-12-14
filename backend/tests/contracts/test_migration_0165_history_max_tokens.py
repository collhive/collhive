"""Migration 0165 - ``system_config.history_max_tokens`` and the ``history_fit``
trace event type.

Fresh schema, the assigned test database, a real up / down / up: the existing
singleton row takes the default (16000), the CHECK refuses 0 and a negative
value, the column is NOT NULL, the trace CHECK names ``history_fit``, and the
downgrade drops the column and its CHECK while the row survives.
"""

from __future__ import annotations

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
CHECK = "ck_system_config_history_max_tokens"
TRACE_CHECK = "ck_audit_trace_events_event_type"


def test_up_down_up_with_default_check_and_surviving_row(migrated_db):
    db = migrated_db("0164")
    engine = sqlalchemy.create_engine(db.sync_url)

    def columns() -> dict[str, dict]:
        return {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns("system_config")}

    def checks() -> set[str]:
        return {
            c["name"] for c in sqlalchemy.inspect(engine).get_check_constraints("system_config")
        }

    def trace_check_text() -> str:
        with engine.begin() as conn:
            return conn.execute(
                T("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
                {"n": TRACE_CHECK},
            ).scalar_one()

    def set_cap(value) -> None:
        with engine.begin() as conn:
            conn.execute(T("UPDATE system_config SET history_max_tokens = :v"), {"v": value})

    select = T("SELECT history_max_tokens FROM system_config")
    try:
        assert "history_max_tokens" not in columns()
        assert "history_fit" not in trace_check_text()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO system_config (id, platform_version) "
                    "SELECT 1, '0.0.0' WHERE NOT EXISTS (SELECT 1 FROM system_config)"
                )
            )

        command.upgrade(db.cfg, "0165")
        assert columns()["history_max_tokens"]["nullable"] is False
        assert CHECK in checks()
        assert "history_fit" in trace_check_text()
        with engine.begin() as conn:
            assert conn.execute(select).scalar_one() == 16000

        set_cap(250)
        for refused in (0, -5):
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                set_cap(refused)
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            set_cap(None)

        command.downgrade(db.cfg, "0164")
        assert "history_max_tokens" not in columns()
        assert CHECK not in checks()
        assert "history_fit" not in trace_check_text()
        with engine.begin() as conn:
            assert conn.execute(T("SELECT count(*) FROM system_config")).scalar_one() == 1

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert conn.execute(select).scalar_one() == 16000
    finally:
        engine.dispose()
