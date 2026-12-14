"""Migration 0152 — ``messages.resume_state`` and the ``turn_resumed`` trace
event type. Fresh schema on the assigned test database, a real
up/down/up: the column is NULL on existing rows and holds bytes, the trace
CHECK admits the new type only from 0152 on, and the downgrade restores the old
set."""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _columns(engine, table: str) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}


def _trace_refused(engine, audit_id, event_type: str) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO audit_trace_events "
                    "(id, audit_event_id, sequence, event_type, actor) "
                    "VALUES (:i, :a, 0, :t, 'supervisor')"
                ),
                {"i": uuid.uuid4(), "a": audit_id, "t": event_type},
            )
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def test_up_down_up_the_column_and_the_trace_check(migrated_db):
    db = migrated_db("0151")
    engine = sqlalchemy.create_engine(db.sync_url)
    user_id, conv_id, msg_id, audit_id = (uuid.uuid4() for _ in range(4))
    try:
        assert "resume_state" not in _columns(engine, "messages")
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:i, :e, 'u', :s, 'user')"
                ),
                {"i": user_id, "e": f"{user_id}@t.local", "s": str(user_id)},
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
            conn.execute(
                T(
                    "INSERT INTO audit_tool_calls (id, user_id, user_role, status) "
                    "VALUES (:a, :u, 'user', 'success')"
                ),
                {"a": audit_id, "u": user_id},
            )
        # The 0151 types are admitted, the new one is not yet.
        assert not _trace_refused(engine, audit_id, "answer_continued")
        assert _trace_refused(engine, audit_id, "turn_resumed")

        command.upgrade(db.cfg, "0152")
        assert "resume_state" in _columns(engine, "messages")
        with engine.begin() as conn:
            # NULL on an existing row; bytes are stored.
            assert (
                conn.execute(
                    T("SELECT resume_state FROM messages WHERE id = :m"), {"m": msg_id}
                ).scalar_one()
                is None
            )
            conn.execute(
                T("UPDATE messages SET resume_state = '\\x0102' WHERE id = :m"), {"m": msg_id}
            )
            assert (
                bytes(
                    conn.execute(
                        T("SELECT resume_state FROM messages WHERE id = :m"), {"m": msg_id}
                    ).scalar_one()
                )
                == b"\x01\x02"
            )
        assert not _trace_refused(engine, audit_id, "turn_resumed")
        assert not _trace_refused(engine, audit_id, "answer_continued")
        assert _trace_refused(engine, audit_id, "not_a_trace_event")

        command.downgrade(db.cfg, "0151")
        assert "resume_state" not in _columns(engine, "messages")
        # The 0151 set again (NOT VALID: the row written at 0152 stays).
        assert _trace_refused(engine, audit_id, "turn_resumed")
        assert not _trace_refused(engine, audit_id, "answer_cut_off")

        command.upgrade(db.cfg, "head")
        assert "resume_state" in _columns(engine, "messages")
    finally:
        engine.dispose()
