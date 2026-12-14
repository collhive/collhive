"""Migration 0173 - compacting old tool results inside one answer.

Fresh schema, the assigned test database, a real up / down / up: the new
``messages.tool_results_compacted`` column (BOOLEAN NOT NULL, default false -
existing rows read as "nothing was compacted") and the ``tool_result_compacted``
trace event type; the downgrade drops the column and restores the trace CHECK
``NOT VALID`` (``audit_trace_events`` is append-only), while rows survive."""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

T = sqlalchemy.text
TRACE_CHECK = "ck_audit_trace_events_event_type"


def test_up_down_up_with_default_and_surviving_rows(migrated_db):
    db = migrated_db("0172")
    engine = sqlalchemy.create_engine(db.sync_url)

    def columns(table: str) -> dict[str, dict]:
        return {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns(table)}

    def constraint(name: str) -> tuple[str, bool]:
        with engine.begin() as conn:
            row = conn.execute(
                T(
                    "SELECT pg_get_constraintdef(oid), convalidated FROM pg_constraint "
                    "WHERE conname = :n"
                ),
                {"n": name},
            ).one()
        return row[0], row[1]

    user_id, conv_id, msg_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        assert "tool_results_compacted" not in columns("messages")
        assert "tool_result_compacted" not in constraint(TRACE_CHECK)[0]
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:u, :e, 'T', :s, 'user')"
                ),
                {"u": user_id, "e": f"{user_id}@t.test", "s": f"sub-{user_id}"},
            )
            conn.execute(
                T("INSERT INTO conversations (id, user_id) VALUES (:c, :u)"),
                {"c": conv_id, "u": user_id},
            )
            conn.execute(
                T(
                    "INSERT INTO messages (id, conversation_id, sequence, role, content) "
                    "VALUES (:m, :c, 1, 'assistant', '\\x00')"
                ),
                {"m": msg_id, "c": conv_id},
            )

        command.upgrade(db.cfg, "0173")
        col = columns("messages")["tool_results_compacted"]
        assert col["nullable"] is False
        assert "tool_result_compacted" in constraint(TRACE_CHECK)[0]
        with engine.begin() as conn:
            # An existing answer reads as "nothing was compacted".
            assert (
                conn.execute(
                    T("SELECT tool_results_compacted FROM messages WHERE id = :m"), {"m": msg_id}
                ).scalar_one()
                is False
            )
            conn.execute(
                T("UPDATE messages SET tool_results_compacted = true WHERE id = :m"),
                {"m": msg_id},
            )

        command.downgrade(db.cfg, "0172")
        assert "tool_results_compacted" not in columns("messages")
        text, validated = constraint(TRACE_CHECK)
        assert "tool_result_compacted" not in text
        # Append-only table: the restored CHECK is NOT VALID (0153 / 0172 precedent).
        assert validated is False
        with engine.begin() as conn:
            assert conn.execute(T("SELECT count(*) FROM messages")).scalar_one() == 1

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT tool_results_compacted FROM messages WHERE id = :m"), {"m": msg_id}
                ).scalar_one()
                is False
            )
    finally:
        engine.dispose()
