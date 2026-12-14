"""Migration 0151 — ``messages.cut_off``, ``automation_runs.cut_off_steps`` and
the ``answer_cut_off`` trace event type. Fresh schema on the
assigned test database, a real up/down/up: existing rows get the defaults, the
trace CHECK admits the new type only from 0151 on, and the downgrade restores
the old set."""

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
                    "VALUES (:i, :a, 0, :t, 'subagent')"
                ),
                {"i": uuid.uuid4(), "a": audit_id, "t": event_type},
            )
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def test_up_down_up_defaults_and_the_trace_check(migrated_db):
    db = migrated_db("0150")
    engine = sqlalchemy.create_engine(db.sync_url)
    user_id, conv_id, msg_id, audit_id = (uuid.uuid4() for _ in range(4))
    try:
        assert "cut_off" not in _columns(engine, "messages")
        assert "cut_off_steps" not in _columns(engine, "automation_runs")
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
        assert _trace_refused(engine, audit_id, "answer_cut_off")

        command.upgrade(db.cfg, "0151")
        assert "cut_off" in _columns(engine, "messages")
        assert "cut_off_reason" in _columns(engine, "messages")
        assert "cut_off_steps" in _columns(engine, "automation_runs")
        # The reason is NULL on an existing row; only the two kinds are stored.
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT cut_off_reason FROM messages WHERE id = :m"), {"m": msg_id}
                ).scalar_one()
                is None
            )
            conn.execute(
                T("UPDATE messages SET cut_off_reason = 'context_window' WHERE id = :m"),
                {"m": msg_id},
            )
        try:
            with engine.begin() as conn:
                conn.execute(
                    T("UPDATE messages SET cut_off_reason = 'bogus' WHERE id = :m"),
                    {"m": msg_id},
                )
            raise AssertionError("an unknown cut_off_reason was accepted")
        except sqlalchemy.exc.IntegrityError:
            pass
        with engine.begin() as conn:
            conn.execute(
                T("UPDATE messages SET cut_off_reason = NULL WHERE id = :m"), {"m": msg_id}
            )
        with engine.connect() as conn:
            # Every existing message is not cut off.
            assert (
                conn.execute(
                    T("SELECT cut_off FROM messages WHERE id = :m"), {"m": msg_id}
                ).scalar_one()
                is False
            )
        assert not _trace_refused(engine, audit_id, "answer_cut_off")
        assert _trace_refused(engine, audit_id, "not_a_trace_event")

        command.downgrade(db.cfg, "0150")
        assert "cut_off" not in _columns(engine, "messages")
        assert "cut_off_reason" not in _columns(engine, "messages")
        assert "cut_off_steps" not in _columns(engine, "automation_runs")
        # The old set again (NOT VALID: the row written at 0150 stays).
        assert _trace_refused(engine, audit_id, "answer_cut_off")

        command.upgrade(db.cfg, "head")
        assert "cut_off" in _columns(engine, "messages")
    finally:
        engine.dispose()
