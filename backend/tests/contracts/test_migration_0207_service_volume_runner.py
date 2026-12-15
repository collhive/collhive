"""Migration 0207 - ``services.storage_volume_runner_id``."""

from __future__ import annotations

import sqlalchemy
from alembic import command


def test_up_down_up_adds_and_drops_the_volume_runner_column(migrated_db):
    db = migrated_db("0206")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "storage_volume_runner_id" not in {
            c["name"] for c in sqlalchemy.inspect(engine).get_columns("services")
        }
        command.upgrade(db.cfg, "0207")
        inspector = sqlalchemy.inspect(engine)
        column = next(
            c for c in inspector.get_columns("services") if c["name"] == "storage_volume_runner_id"
        )
        assert column["nullable"] is True
        fks = [
            fk
            for fk in inspector.get_foreign_keys("services")
            if fk["constrained_columns"] == ["storage_volume_runner_id"]
        ]
        assert [(fk["referred_table"], fk["options"].get("ondelete")) for fk in fks] == [
            ("sandbox_runners", "SET NULL")
        ]
        command.downgrade(db.cfg, "0206")
        assert "storage_volume_runner_id" not in {
            c["name"] for c in sqlalchemy.inspect(engine).get_columns("services")
        }
        command.upgrade(db.cfg, "0207")
    finally:
        engine.dispose()
