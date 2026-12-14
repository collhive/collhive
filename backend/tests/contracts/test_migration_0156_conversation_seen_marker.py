"""Migration 0156 - the conversation seen marker:
``conversations.last_seen_message_id``, backfilled so every existing conversation
starts as seen. Fresh schema on the assigned test database, a real up/down/up."""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _columns(engine, table: str) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}


def test_up_down_up_adds_the_marker_and_backfills_existing_conversations_as_seen(migrated_db):
    db = migrated_db("0155")
    engine = sqlalchemy.create_engine(db.sync_url)
    user_id = uuid.uuid4()
    answered, unanswered = uuid.uuid4(), uuid.uuid4()
    first_reply, latest_reply, lone_prompt = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        assert "last_seen_message_id" not in _columns(engine, "conversations")
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:i, :e, 'u', :s, 'user')"
                ),
                {"i": user_id, "e": f"{user_id}@t.local", "s": str(user_id)},
            )
            for conv in (answered, unanswered):
                conn.execute(
                    T("INSERT INTO conversations (id, user_id) VALUES (:c, :u)"),
                    {"c": conv, "u": user_id},
                )
            message = (
                "INSERT INTO messages (id, conversation_id, sequence, role, content) "
                "VALUES (:m, :c, :s, :r, '\\x00')"
            )
            conn.execute(T(message), {"m": uuid.uuid4(), "c": answered, "s": 1, "r": "user"})
            conn.execute(T(message), {"m": first_reply, "c": answered, "s": 2, "r": "assistant"})
            conn.execute(T(message), {"m": uuid.uuid4(), "c": answered, "s": 3, "r": "user"})
            conn.execute(T(message), {"m": latest_reply, "c": answered, "s": 4, "r": "assistant"})
            conn.execute(T(message), {"m": lone_prompt, "c": unanswered, "s": 1, "r": "user"})

        command.upgrade(db.cfg, "0156")
        assert "last_seen_message_id" in _columns(engine, "conversations")
        with engine.begin() as conn:
            marker = {
                row.id: row.last_seen_message_id
                for row in conn.execute(T("SELECT id, last_seen_message_id FROM conversations"))
            }
        # Every existing conversation starts SEEN: its latest message is the marker
        # (the reply; for a prompt that was never answered, the prompt).
        assert marker[answered] == latest_reply
        assert marker[unanswered] == lone_prompt

        command.downgrade(db.cfg, "0155")
        assert "last_seen_message_id" not in _columns(engine, "conversations")
        command.upgrade(db.cfg, "0156")
        with engine.begin() as conn:
            again = conn.execute(
                T("SELECT last_seen_message_id FROM conversations WHERE id = :c"), {"c": answered}
            ).scalar_one()
        assert again == latest_reply
    finally:
        engine.dispose()
