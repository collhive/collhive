"""Migration 0160 - the per-process activity row:
``process_activity`` with its columns, defaults and ``updated_at`` index. Fresh
schema on the assigned test database, a real up/down/up."""

from __future__ import annotations

import sqlalchemy
from alembic import command

T = sqlalchemy.text


def test_up_down_up_creates_and_drops_process_activity(migrated_db):
    db = migrated_db("0159")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "process_activity" not in sqlalchemy.inspect(engine).get_table_names()

        command.upgrade(db.cfg, "0160")
        insp = sqlalchemy.inspect(engine)
        columns = {c["name"]: c for c in insp.get_columns("process_activity")}
        assert set(columns) == {
            "id",
            "role",
            "label",
            "application_name",
            "started_at",
            "updated_at",
            "snapshot",
        }
        assert all(not c["nullable"] for c in columns.values())
        assert str(columns["snapshot"]["type"]) == "JSONB"
        assert "ix_process_activity_updated_at" in {
            i["name"] for i in insp.get_indexes("process_activity")
        }
        assert insp.get_pk_constraint("process_activity")["constrained_columns"] == ["id"]

        command.downgrade(db.cfg, "0159")
        assert "process_activity" not in sqlalchemy.inspect(engine).get_table_names()

        command.upgrade(db.cfg, "0160")
        assert "process_activity" in sqlalchemy.inspect(engine).get_table_names()
    finally:
        engine.dispose()
