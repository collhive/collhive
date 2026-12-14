"""Migration 0199 - a failed turn's error code, phase and exception type on its audit
row: three nullable columns on ``audit_tool_calls`` and a CHECK on the
phase. A row written before the migration keeps NULLs (no backfill). Real up/down/up."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command
from sqlalchemy.exc import IntegrityError

T = sqlalchemy.text
NEW = {"error_code", "error_phase", "error_type"}


def _columns(engine) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns("audit_tool_calls")}


def _insert_row(conn, user_id: uuid.UUID, **extra) -> uuid.UUID:
    row_id = uuid.uuid4()
    cols = ", ".join(["id", "user_id", "user_role", "status", *extra])
    vals = ", ".join([":id", ":u", "'user'", "'error'", *[f":{k}" for k in extra]])
    conn.execute(
        T(f"INSERT INTO audit_tool_calls ({cols}) VALUES ({vals})"),
        {"id": row_id, "u": user_id, **extra},
    )
    return row_id


def test_up_down_up_adds_nullable_columns_and_checks_the_phase(migrated_db):
    db = migrated_db("0198")
    engine = sqlalchemy.create_engine(db.sync_url)
    user_id, old_row = uuid.uuid4(), None
    try:
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:i, :e, 'u', :s, 'user')"
                ),
                {"i": user_id, "e": f"{user_id}@t.local", "s": str(user_id)},
            )
            old_row = _insert_row(conn, user_id)
        assert not NEW & _columns(engine)

        command.upgrade(db.cfg, "0199")
        assert NEW <= _columns(engine)
        with engine.begin() as conn:
            # No backfill: the old row keeps NULLs.
            assert conn.execute(
                T("SELECT error_code, error_phase, error_type FROM audit_tool_calls WHERE id = :i"),
                {"i": old_row},
            ).one() == (None, None, None)
            new_row = _insert_row(
                conn,
                user_id,
                error_code="tool_error",
                error_phase="tool",
                error_type="McpCallError",
            )
            assert new_row
        for phase in ("routing", "model", "tool", "answer", "other"):
            with engine.begin() as conn:
                _insert_row(conn, user_id, error_phase=phase)
        with pytest.raises(IntegrityError), engine.begin() as conn:
            _insert_row(conn, user_id, error_phase="nowhere")

        command.downgrade(db.cfg, "0198")
        assert not NEW & _columns(engine)
        command.upgrade(db.cfg, "0199")
        assert NEW <= _columns(engine)
    finally:
        engine.dispose()
