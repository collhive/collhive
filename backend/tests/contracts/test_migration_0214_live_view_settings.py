"""Migration 0214 - the live view settings. The new columns, their defaults and their CHECKs
(rate 1..30, frame size 16 KiB..2 MiB, the stored ``stream`` shape), and a downgrade that refuses
while a live view is set and otherwise removes everything."""

from __future__ import annotations

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text

NEW_COLUMNS = {
    "service_tool_settings": {"live_view"},
    "services": {"stream", "stream_daemon_safe", "stream_max_fps", "stream_max_frame_bytes"},
    "service_revisions": {"stream"},
    "environment_tools": {"live_view"},
    "execution_environments": {"stream_max_fps", "stream_max_frame_bytes"},
}
CHECKS = {
    "ck_services_stream_max_fps": ">= 1) AND (stream_max_fps <= 30",
    "ck_execution_environments_stream_max_fps": ">= 1) AND (stream_max_fps <= 30",
    "ck_services_stream_max_frame_bytes": ">= 16384) AND (stream_max_frame_bytes <= 2097152",
    "ck_execution_environments_stream_max_frame_bytes": (
        ">= 16384) AND (stream_max_frame_bytes <= 2097152"
    ),
    "ck_services_stream": "jsonb_typeof",
    "ck_service_revisions_stream": "jsonb_typeof",
}


def _columns(engine, table: str) -> dict[str, dict]:
    return {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns(table)}


def _check(engine, name: str) -> str | None:
    with engine.connect() as conn:
        return conn.execute(
            T("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
            {"n": name},
        ).scalar_one_or_none()


def _default(engine, table: str, column: str) -> str:
    with engine.connect() as conn:
        return conn.execute(
            T(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_name = :t AND column_name = :c"
            ),
            {"t": table, "c": column},
        ).scalar_one()


def test_up_down_up_adds_the_columns_with_their_defaults_and_checks(migrated_db):
    db = migrated_db("0213")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        for table, names in NEW_COLUMNS.items():
            assert not names & set(_columns(engine, table))
        assert all(_check(engine, name) is None for name in CHECKS)

        command.upgrade(db.cfg, "0214")
        for table, names in NEW_COLUMNS.items():
            assert names <= set(_columns(engine, table)), table
        # Off by default everywhere; the limits default to 10 per second and 512 KiB.
        assert _columns(engine, "service_tool_settings")["live_view"]["nullable"] is True
        assert _columns(engine, "services")["stream"]["nullable"] is True
        assert _columns(engine, "environment_tools")["live_view"]["nullable"] is False
        assert _default(engine, "environment_tools", "live_view") == "false"
        assert _default(engine, "services", "stream_daemon_safe") == "false"
        for table in ("services", "execution_environments"):
            assert _default(engine, table, "stream_max_fps") == "10"
            assert _default(engine, table, "stream_max_frame_bytes") == "524288"
        for name, fragment in CHECKS.items():
            assert fragment in (_check(engine, name) or ""), name

        command.downgrade(db.cfg, "0213")
        for table, names in NEW_COLUMNS.items():
            assert not names & set(_columns(engine, table)), table
        assert all(_check(engine, name) is None for name in CHECKS)

        command.upgrade(db.cfg, "0214")
        assert "live_view" in _columns(engine, "environment_tools")
    finally:
        engine.dispose()


def test_a_downgrade_refuses_while_a_live_view_is_set(migrated_db):
    db = migrated_db("0214")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO mcp_servers (id, display_name, kind, enabled) "
                    "VALUES (gen_random_uuid(), 'Shots', 'environment', false)"
                )
            )
            server = conn.execute(T("SELECT id FROM mcp_servers LIMIT 1")).scalar_one()
            conn.execute(T("INSERT INTO execution_environments (id) VALUES (:s)"), {"s": server})
            conn.execute(
                T(
                    "INSERT INTO environment_tools (id, environment_id, name, position, "
                    "description, input_schema, argv_template, timeout_seconds, read_only, "
                    "destructive, live_view) VALUES (gen_random_uuid(), :s, 'watch', 0, '', "
                    "'{}'::jsonb, CAST(:argv AS jsonb), 30, false, false, true)"
                ),
                {"s": server, "argv": '["watch"]'},
            )
        with pytest.raises(RuntimeError, match="live view"):
            command.downgrade(db.cfg, "0213")
    finally:
        engine.dispose()
