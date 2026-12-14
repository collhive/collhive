"""Migration 0155 - paused chat turns:
``messages.turn_wait_reason`` and the ``turn_paused`` trace type. Fresh schema
on the assigned test database, a real up/down/up."""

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


def test_up_down_up_wait_reason_column_check_and_trace_type(migrated_db):
    db = migrated_db("0154")
    engine = sqlalchemy.create_engine(db.sync_url)
    user_id, conv_id, audit_id, paused_id = (uuid.uuid4() for _ in range(4))
    try:
        assert "turn_wait_reason" not in _columns(engine, "messages")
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
        assert _trace_refused(engine, audit_id, "turn_paused")
        assert not _trace_refused(engine, audit_id, "turn_stopped")

        command.upgrade(db.cfg, "0155")
        assert "turn_wait_reason" in _columns(engine, "messages")
        assert not _trace_refused(engine, audit_id, "turn_paused")
        reason_sql = (
            "INSERT INTO messages (id, conversation_id, sequence, role, content, "
            "turn_status, turn_wait_reason) VALUES (:m, :c, :s, 'user', '\\x00', 'paused', :r)"
        )
        for i, reason in enumerate(["tool_limit", "desktop", None]):
            assert not _refused(
                engine,
                reason_sql,
                {
                    "m": paused_id if i == 0 else uuid.uuid4(),
                    "c": conv_id,
                    "s": 10 + i,
                    "r": reason,
                },
            )
        assert _refused(
            engine, reason_sql, {"m": uuid.uuid4(), "c": conv_id, "s": 20, "r": "bogus"}
        )

        command.downgrade(db.cfg, "0154")
        assert "turn_wait_reason" not in _columns(engine, "messages")
        # A prompt that was paused is ended by the downgrade (no `paused` without a reason).
        with engine.begin() as conn:
            row = conn.execute(
                T("SELECT turn_status, heartbeat_ended FROM messages WHERE id = :m"),
                {"m": paused_id},
            ).one()
        assert row.turn_status == "ended" and row.heartbeat_ended is True
        assert _trace_refused(engine, audit_id, "turn_paused")
        assert not _trace_refused(engine, audit_id, "turn_stopped")

        command.upgrade(db.cfg, "head")
        assert "turn_wait_reason" in _columns(engine, "messages")
        assert not _trace_refused(engine, audit_id, "turn_paused")
    finally:
        engine.dispose()
