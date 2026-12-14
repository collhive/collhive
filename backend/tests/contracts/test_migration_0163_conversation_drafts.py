"""Migration 0163 - the conversation_drafts table (part 2): a real
up/down/up, the table has the primary key and both cascading foreign keys."""

from __future__ import annotations

import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _exists(engine) -> bool:
    with engine.connect() as conn:
        return (
            conn.execute(T("SELECT to_regclass('public.conversation_drafts')")).scalar() is not None
        )


def test_up_down_up_creates_and_drops_the_drafts_table(migrated_db):
    db = migrated_db("0162")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert not _exists(engine)

        command.upgrade(db.cfg, "0163")
        assert _exists(engine)
        with engine.connect() as conn:
            fks = conn.execute(
                T(
                    "SELECT confrelid::regclass::text, confdeltype FROM pg_constraint "
                    "WHERE conrelid = 'conversation_drafts'::regclass AND contype = 'f'"
                )
            ).all()
            pk = (
                conn.execute(
                    T(
                        "SELECT a.attname FROM pg_index i JOIN pg_attribute a "
                        "ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
                        "WHERE i.indrelid = 'conversation_drafts'::regclass AND i.indisprimary"
                    )
                )
                .scalars()
                .all()
            )
        assert sorted(fks) == [("conversations", "c"), ("users", "c")]
        assert pk == ["conversation_id"]

        command.downgrade(db.cfg, "0162")
        assert not _exists(engine)

        command.upgrade(db.cfg, "0163")
        assert _exists(engine)
    finally:
        engine.dispose()
