"""Migration 0157 - the bus's large-frame store:
``bus_payloads`` and ``messages.turn_frame_id``. Fresh schema on the assigned
test database, a real up/down/up."""

from __future__ import annotations

import sqlalchemy
from alembic import command

T = sqlalchemy.text


def test_up_down_up_adds_and_drops_the_payload_table_and_the_turn_frame_id(migrated_db):
    db = migrated_db("0156")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        insp = sqlalchemy.inspect(engine)
        assert "bus_payloads" not in insp.get_table_names()
        assert "turn_frame_id" not in {c["name"] for c in insp.get_columns("messages")}

        command.upgrade(db.cfg, "0157")
        insp = sqlalchemy.inspect(engine)
        columns = {c["name"]: c for c in insp.get_columns("bus_payloads")}
        assert set(columns) == {"id", "payload", "created_at"}
        assert not columns["payload"]["nullable"]
        assert not columns["created_at"]["nullable"]
        assert "ix_bus_payloads_created_at" in {i["name"] for i in insp.get_indexes("bus_payloads")}
        frame_id = {c["name"]: c for c in insp.get_columns("messages")}["turn_frame_id"]
        assert frame_id["nullable"]

        command.downgrade(db.cfg, "0156")
        insp = sqlalchemy.inspect(engine)
        assert "bus_payloads" not in insp.get_table_names()
        assert "turn_frame_id" not in {c["name"] for c in insp.get_columns("messages")}

        command.upgrade(db.cfg, "0157")
        assert "bus_payloads" in sqlalchemy.inspect(engine).get_table_names()
    finally:
        engine.dispose()
