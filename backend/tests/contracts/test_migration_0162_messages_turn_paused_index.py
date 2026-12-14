"""Migration 0162 - the partial index on paused chat turns:
a real up/down/up, and the index exists with its predicate."""

from __future__ import annotations

import sqlalchemy
from alembic import command

T = sqlalchemy.text
INDEX = "ix_messages_turn_paused"


def _definition(engine) -> str | None:
    with engine.connect() as conn:
        return conn.execute(
            T("SELECT indexdef FROM pg_indexes WHERE tablename = 'messages' AND indexname = :n"),
            {"n": INDEX},
        ).scalar()


def test_up_down_up_creates_and_drops_the_paused_index(migrated_db):
    db = migrated_db("0161")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert _definition(engine) is None

        command.upgrade(db.cfg, "0162")
        definition = _definition(engine)
        assert definition is not None
        assert "(created_at)" in definition
        assert "turn_status = 'paused'" in definition

        command.downgrade(db.cfg, "0161")
        assert _definition(engine) is None

        command.upgrade(db.cfg, "0162")
        assert _definition(engine) is not None
    finally:
        engine.dispose()
