"""Migration 0204 - what the runner last reported of a service's data folder: four columns on
``services`` (volume exists, bytes used, locked, measured at), and the two audit action types
``service_storage_changed`` / ``service_storage_deleted`` added to the action-type CHECK."""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

T = sqlalchemy.text
COLUMNS = {"storage_volume_exists", "storage_used_bytes", "storage_locked", "storage_measured_at"}


def _columns(engine) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns("services")}


def _new_service(engine) -> uuid.UUID:
    sid = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, :n, 'service')"),
            {"i": sid, "n": f"S {sid.hex[:6]}"},
        )
        conn.execute(
            T("INSERT INTO services (id, runtime, source) VALUES (:i, 'python', '')"), {"i": sid}
        )
    return sid


def _constraint(engine) -> str:
    with engine.connect() as conn:
        return conn.execute(
            T(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_audit_admin_actions_action_type'"
            )
        ).scalar_one()


def test_up_down_up_keeps_existing_services_unmeasured_and_extends_the_audit_check(migrated_db):
    db = migrated_db("0203")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert not COLUMNS & _columns(engine)
        before = _constraint(engine)
        assert "service_storage_changed" not in before
        existing = _new_service(engine)

        command.upgrade(db.cfg, "0204")
        assert COLUMNS <= _columns(engine)
        with engine.begin() as conn:
            row = conn.execute(
                T(
                    "SELECT storage_volume_exists, storage_used_bytes, storage_locked, "
                    "storage_measured_at FROM services WHERE id = :i"
                ),
                {"i": existing},
            ).one()
        assert tuple(row) == (False, None, False, None)
        after = _constraint(engine)
        assert "'service_storage_changed'" in after and "'service_storage_deleted'" in after
        # Every earlier value is still allowed.
        assert "'service_runner_changed'" in after and "'service_updated'" in after

        command.downgrade(db.cfg, "0203")
        assert not COLUMNS & _columns(engine)
        assert "service_storage_changed" not in _constraint(engine)
        assert "'service_runner_changed'" in _constraint(engine)
        command.upgrade(db.cfg, "0204")
        assert COLUMNS <= _columns(engine)
        assert "'service_storage_deleted'" in _constraint(engine)
    finally:
        engine.dispose()
