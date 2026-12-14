"""Migration 0168 - the ``ask_user`` built-in tool.

Fresh schema, the assigned test database, a real up / down / up: the two new
``messages`` columns, ``user_choice`` accepted by the wait-reason CHECK, the
trace-event CHECK and the built-in tool CHECK (and refused before), a stray NULL
built-in attachment pinned to the explicit list from before this migration (no persona is granted
the new tool), the downgrade refusing while an attachment names the tool, and
ending a turn paused on a question.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
_OLD_TOOLS = [
    "download_file",
    "list_my_skills",
    "read_my_skill",
    "create_my_skill",
    "update_my_skill",
    "delete_my_skill",
    "suggest_next_prompt",
    "save_helper",
    "delete_helper",
]
_INSERT_TOOL = T("INSERT INTO builtin_tool_settings (tool, settings) VALUES (:t, '{}'::jsonb)")


def _tool_refused(engine, tool: str) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(_INSERT_TOOL, {"t": tool})
            conn.execute(T("DELETE FROM builtin_tool_settings"))
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _columns(engine) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns("messages")}


def _constraint(engine, name: str) -> str:
    with engine.connect() as conn:
        return conn.execute(
            T("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
            {"n": name},
        ).scalar_one()


def _seed_paused_prompt(engine, reason: str) -> uuid.UUID:
    user_id, conv_id, msg_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T(
                "INSERT INTO users (id, email, display_name, sso_subject, role) "
                "VALUES (:i, :e, 'u', :s, 'user')"
            ),
            {"i": user_id, "e": f"{user_id}@t.com", "s": str(user_id)},
        )
        conn.execute(
            T("INSERT INTO conversations (id, user_id) VALUES (:i, :u)"),
            {"i": conv_id, "u": user_id},
        )
        conn.execute(
            T(
                "INSERT INTO messages (id, conversation_id, sequence, role, content, "
                "turn_status, turn_wait_reason, heartbeat_ended) "
                "VALUES (:i, :c, 1, 'user', 'x', 'paused', :r, true)"
            ),
            {"i": msg_id, "c": conv_id, "r": reason},
        )
    return msg_id


def test_up_down_up(migrated_db):
    db = migrated_db("0167")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert not {"turn_paused_at", "user_choices"} & _columns(engine)
        assert _tool_refused(engine, "ask_user")
        assert "user_choice" not in _constraint(engine, "ck_messages_turn_wait_reason")
        assert "user_choice" not in _constraint(engine, "ck_audit_trace_events_event_type")

        server_id, persona_id = uuid.uuid4(), uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 'b', 'builtin')"),
                {"i": server_id},
            )
            conn.execute(
                T("INSERT INTO personas (id, name) VALUES (:i, :n)"),
                {"i": persona_id, "n": f"p-{persona_id}"},
            )
            conn.execute(
                T(
                    "INSERT INTO persona_servers (persona_id, mcp_server_id, tool_names) "
                    "VALUES (:p, :s, NULL)"
                ),
                {"p": persona_id, "s": server_id},
            )
        tool_paused = _seed_paused_prompt(engine, "tool_limit")

        command.upgrade(db.cfg, "0168")
        assert {"turn_paused_at", "user_choices"} <= _columns(engine)
        assert not _tool_refused(engine, "ask_user")
        assert _tool_refused(engine, "not_a_tool")
        assert "user_choice" in _constraint(engine, "ck_messages_turn_wait_reason")
        assert "user_choice" in _constraint(engine, "ck_audit_trace_events_event_type")
        with engine.connect() as conn:
            names = conn.execute(T("SELECT tool_names FROM persona_servers")).scalar_one()
            stamp = conn.execute(
                T("SELECT turn_paused_at FROM messages WHERE id = :i"), {"i": tool_paused}
            ).scalar_one()
        # No persona is granted the new tool: the list from before this migration, exactly.
        assert sorted(names) == sorted(_OLD_TOOLS)
        assert stamp is not None  # a pause already waiting is stamped

        question = _seed_paused_prompt(engine, "user_choice")

        with engine.begin() as conn:
            conn.execute(T("UPDATE persona_servers SET tool_names = ARRAY['ask_user']"))
        with pytest.raises(RuntimeError, match="Refusing to downgrade 0168"):
            command.downgrade(db.cfg, "0167")
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM persona_servers"))

        command.downgrade(db.cfg, "0167")
        assert not {"turn_paused_at", "user_choices"} & _columns(engine)
        assert _tool_refused(engine, "ask_user")
        assert "user_choice" not in _constraint(engine, "ck_messages_turn_wait_reason")
        with engine.connect() as conn:
            row = conn.execute(
                T("SELECT turn_status, turn_wait_reason FROM messages WHERE id = :i"),
                {"i": question},
            ).one()
        assert tuple(row) == ("ended", None)  # a turn waiting on a question ends

        command.upgrade(db.cfg, "head")
        assert {"turn_paused_at", "user_choices"} <= _columns(engine)
        assert not _tool_refused(engine, "ask_user")
    finally:
        engine.dispose()
