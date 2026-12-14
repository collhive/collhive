"""Migration 0153 - detached chat turns: ``messages.turn_status``,
``messages.turn_checkpoint``, ``stopped`` in the cut-off CHECK, the
``turn_stopped`` trace type and ``system_config.chat_user_running_turns_limit``.
Fresh schema on the assigned test database, a real up/down/up."""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _columns(engine, table: str) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}


def _refused(engine, sql: str, params: dict) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params)
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _trace_refused(engine, audit_id, event_type: str) -> bool:
    return _refused(
        engine,
        "INSERT INTO audit_trace_events (id, audit_event_id, sequence, event_type, actor) "
        "VALUES (:i, :a, 0, :t, 'supervisor')",
        {"i": uuid.uuid4(), "a": audit_id, "t": event_type},
    )


def test_up_down_up_columns_checks_and_trace_type(migrated_db):
    db = migrated_db("0152")
    engine = sqlalchemy.create_engine(db.sync_url)
    user_id, conv_id, audit_id = (uuid.uuid4() for _ in range(3))
    try:
        assert "turn_status" not in _columns(engine, "messages")
        assert "turn_checkpoint" not in _columns(engine, "messages")
        assert "chat_user_running_turns_limit" not in _columns(engine, "system_config")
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
                    "INSERT INTO audit_tool_calls (id, user_id, user_role, status) "
                    "VALUES (:a, :u, 'user', 'success')"
                ),
                {"a": audit_id, "u": user_id},
            )
        stopped_sql = (
            "INSERT INTO messages (id, conversation_id, sequence, role, content, "
            "cut_off, cut_off_reason) VALUES (:m, :c, :s, 'assistant', '\\x00', true, 'stopped')"
        )
        assert _refused(engine, stopped_sql, {"m": uuid.uuid4(), "c": conv_id, "s": 1})
        assert _trace_refused(engine, audit_id, "turn_stopped")

        command.upgrade(db.cfg, "0153")
        assert {"turn_status", "turn_checkpoint"} <= _columns(engine, "messages")
        assert "chat_user_running_turns_limit" in _columns(engine, "system_config")
        # `stopped` is a cut-off reason now; the trace type is admitted.
        assert not _refused(engine, stopped_sql, {"m": uuid.uuid4(), "c": conv_id, "s": 2})
        assert not _trace_refused(engine, audit_id, "turn_stopped")
        assert not _trace_refused(engine, audit_id, "turn_resumed")
        # The turn status CHECK admits the four states and nothing else; NULL is fine.
        status_sql = (
            "INSERT INTO messages (id, conversation_id, sequence, role, content, turn_status) "
            "VALUES (:m, :c, :s, 'user', '\\x00', :st)"
        )
        for i, st in enumerate(["queued", "running", "paused", "ended", None]):
            assert not _refused(
                engine, status_sql, {"m": uuid.uuid4(), "c": conv_id, "s": 10 + i, "st": st}
            )
        assert _refused(
            engine, status_sql, {"m": uuid.uuid4(), "c": conv_id, "s": 20, "st": "bogus"}
        )
        # The per-user limit: default 5, 1..100.
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT chat_user_running_turns_limit FROM system_config")
                ).scalar_one()
                == 5
            )
        for bad in (0, 101):
            assert _refused(
                engine,
                "UPDATE system_config SET chat_user_running_turns_limit = :v",
                {"v": bad},
            )

        command.downgrade(db.cfg, "0152")
        assert not ({"turn_status", "turn_checkpoint"} & _columns(engine, "messages"))
        assert "chat_user_running_turns_limit" not in _columns(engine, "system_config")
        # The stored `stopped` answer became `length`; the old CHECK is back.
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT count(*) FROM messages WHERE cut_off_reason = 'stopped'")
                ).scalar_one()
                == 0
            )
        assert _refused(engine, stopped_sql, {"m": uuid.uuid4(), "c": conv_id, "s": 30})
        assert _trace_refused(engine, audit_id, "turn_stopped")
        assert not _trace_refused(engine, audit_id, "turn_resumed")

        command.upgrade(db.cfg, "head")
        assert {"turn_status", "turn_checkpoint"} <= _columns(engine, "messages")
    finally:
        engine.dispose()
