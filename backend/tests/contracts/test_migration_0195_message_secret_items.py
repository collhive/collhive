"""Migration 0195 - the reveal box's secrets on a message.

An up / down / up on a copy of the schema at 0194: ``messages`` gains the nullable sealed
blob and its expiry stamp (and the partial index), existing rows read NULL, and the
downgrade drops them.
"""

from __future__ import annotations

import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _columns(engine) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns("messages")}


def _indexes(engine) -> set[str]:
    return {i["name"] for i in sqlalchemy.inspect(engine).get_indexes("messages")}


def test_up_down_up(migrated_db):
    db = migrated_db("0194")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert not {"secret_items", "secret_items_expires_at"} & _columns(engine)

        command.upgrade(db.cfg, "0195")
        assert {"secret_items", "secret_items_expires_at"} <= _columns(engine)
        assert "ix_messages_secret_items_expiry" in _indexes(engine)
        with engine.connect() as conn:
            cols = {
                r[0]: r[1]
                for r in conn.execute(
                    T(
                        "SELECT column_name, is_nullable FROM information_schema.columns "
                        "WHERE table_name = 'messages' AND column_name LIKE 'secret_items%'"
                    )
                )
            }
        assert cols == {"secret_items": "YES", "secret_items_expires_at": "YES"}

        command.downgrade(db.cfg, "0194")
        assert not {"secret_items", "secret_items_expires_at"} & _columns(engine)
        assert "ix_messages_secret_items_expiry" not in _indexes(engine)

        command.upgrade(db.cfg, "0195")
        assert {"secret_items", "secret_items_expires_at"} <= _columns(engine)
    finally:
        engine.dispose()
