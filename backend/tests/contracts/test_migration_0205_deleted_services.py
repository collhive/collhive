"""Migration 0205 - the ``deleted_services`` tombstone table."""

from __future__ import annotations

import sqlalchemy
from alembic import command


def test_up_down_up_creates_and_drops_the_tombstone_table(migrated_db):
    db = migrated_db("0204")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "deleted_services" not in sqlalchemy.inspect(engine).get_table_names()
        command.upgrade(db.cfg, "0205")
        columns = {c["name"] for c in sqlalchemy.inspect(engine).get_columns("deleted_services")}
        assert columns == {"service_id", "deleted_at"}
        command.downgrade(db.cfg, "0204")
        assert "deleted_services" not in sqlalchemy.inspect(engine).get_table_names()
        command.upgrade(db.cfg, "0205")
        assert "deleted_services" in sqlalchemy.inspect(engine).get_table_names()
    finally:
        engine.dispose()
