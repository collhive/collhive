"""Migration 0209 - `services.daemon_state` (JSONB, NULL: nothing remembered). Every existing
service keeps NULL, and the column goes away on downgrade."""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _columns(engine) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns("services")}


def test_up_down_up_leaves_existing_services_with_no_state(migrated_db):
    db = migrated_db("0208")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "daemon_state" not in _columns(engine)
        existing = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 'Old', 'service')"),
                {"i": existing},
            )
            conn.execute(
                T("INSERT INTO services (id, runtime, source) VALUES (:i, 'python', '')"),
                {"i": existing},
            )

        command.upgrade(db.cfg, "0209")
        assert "daemon_state" in _columns(engine)
        with engine.begin() as conn:
            value = conn.execute(
                T("SELECT daemon_state FROM services WHERE id = :i"), {"i": existing}
            ).scalar_one()
            assert value is None
            conn.execute(
                T("UPDATE services SET daemon_state = CAST(:s AS jsonb) WHERE id = :i"),
                {"i": existing, "s": '{"web": {"revision_id": "r", "failed_at": null}}'},
            )

        command.downgrade(db.cfg, "0208")
        assert "daemon_state" not in _columns(engine)
        command.upgrade(db.cfg, "0209")
        assert "daemon_state" in _columns(engine)
    finally:
        engine.dispose()
