"""Migration 0167 - the ``audit_tool_calls (conversation_id, timestamp)`` index
a real up/down/up. The ORM declared an index on ``conversation_id``
that no migration ever created; the index exists after upgrade, is gone after
downgrade, and the model declares the very same one (name and columns)."""

from __future__ import annotations

import sqlalchemy
from alembic import command

from backend.db.models.governance import AuditEvent

T = sqlalchemy.text
INDEX = "ix_audit_tool_calls_conversation_id_timestamp"
COLUMNS = ["conversation_id", "timestamp"]


def _columns(engine) -> list[str] | None:
    insp = sqlalchemy.inspect(engine)
    for ix in insp.get_indexes("audit_tool_calls"):
        if ix["name"] == INDEX:
            return list(ix["column_names"])
    return None


def test_up_down_up_creates_and_drops_the_index(migrated_db):
    db = migrated_db("0166")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert _columns(engine) is None

        command.upgrade(db.cfg, "0167")
        assert _columns(engine) == COLUMNS

        command.downgrade(db.cfg, "0166")
        assert _columns(engine) is None

        command.upgrade(db.cfg, "0167")
        assert _columns(engine) == COLUMNS
    finally:
        engine.dispose()


def test_model_declares_the_same_index_and_no_stray_conversation_id_index():
    declared = {ix.name: [c.name for c in ix.columns] for ix in AuditEvent.__table__.indexes}
    assert declared.get(INDEX) == COLUMNS
    # The column-level ``index=True`` would autogenerate a second, unmigrated
    # ``ix_audit_tool_calls_conversation_id``.
    assert "ix_audit_tool_calls_conversation_id" not in declared
