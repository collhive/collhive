"""Migration 0158 - the chat runner queue and runner presence: ``messages.turn_request`` /
``turn_queued_at`` / ``turn_runner_id`` /
``turn_requeues``, the two partial indexes, and ``chat_runners``. Fresh schema on
the assigned test database, a real up/down/up."""

from __future__ import annotations

import sqlalchemy
from alembic import command

T = sqlalchemy.text

NEW_MESSAGE_COLUMNS = {"turn_request", "turn_queued_at", "turn_runner_id", "turn_requeues"}


def test_up_down_up_adds_and_drops_the_queue_columns_indexes_and_runner_table(migrated_db):
    db = migrated_db("0157")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        insp = sqlalchemy.inspect(engine)
        assert "chat_runners" not in insp.get_table_names()
        assert not NEW_MESSAGE_COLUMNS & {c["name"] for c in insp.get_columns("messages")}

        command.upgrade(db.cfg, "0158")
        insp = sqlalchemy.inspect(engine)
        messages = {c["name"]: c for c in insp.get_columns("messages")}
        assert NEW_MESSAGE_COLUMNS <= set(messages)
        assert messages["turn_request"]["nullable"]
        assert messages["turn_queued_at"]["nullable"]
        assert messages["turn_runner_id"]["nullable"]
        assert not messages["turn_requeues"]["nullable"]
        indexes = {i["name"]: i for i in insp.get_indexes("messages")}
        assert {"ix_messages_turn_queue", "ix_messages_turn_active"} <= set(indexes)
        runners = {c["name"]: c for c in insp.get_columns("chat_runners")}
        assert set(runners) == {"id", "label", "started_at", "heartbeat_at", "slots_in_use", "cap"}
        assert all(not c["nullable"] for c in runners.values())
        assert "ix_chat_runners_heartbeat_at" in {
            i["name"] for i in insp.get_indexes("chat_runners")
        }
        with engine.connect() as conn:
            default = conn.execute(
                T(
                    "SELECT column_default FROM information_schema.columns "
                    "WHERE table_name='messages' AND column_name='turn_requeues'"
                )
            ).scalar_one()
        assert default == "0"

        command.downgrade(db.cfg, "0157")
        insp = sqlalchemy.inspect(engine)
        assert "chat_runners" not in insp.get_table_names()
        assert not NEW_MESSAGE_COLUMNS & {c["name"] for c in insp.get_columns("messages")}
        assert not {"ix_messages_turn_queue", "ix_messages_turn_active"} & {
            i["name"] for i in insp.get_indexes("messages")
        }

        command.upgrade(db.cfg, "0158")
        insp = sqlalchemy.inspect(engine)
        assert "chat_runners" in insp.get_table_names()
        assert NEW_MESSAGE_COLUMNS <= {c["name"] for c in insp.get_columns("messages")}
    finally:
        engine.dispose()


def test_queued_and_running_rows_get_a_queue_time_from_their_heartbeat(migrated_db):
    """Rows that are queued or running at upgrade time keep a sane queue order."""
    db = migrated_db("0157")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, role, sso_subject) "
                    "VALUES (gen_random_uuid(), 'u@x.test', 'U', 'user', 'sub-0158') "
                    "RETURNING id"
                )
            ).scalar_one()
            conv_id = conn.execute(
                T(
                    "INSERT INTO conversations (id, user_id) VALUES (gen_random_uuid(), :u) "
                    "RETURNING id"
                ),
                {"u": user_id},
            ).scalar_one()
            for seq, status in ((1, "queued"), (2, "running"), (3, "ended")):
                conn.execute(
                    T(
                        "INSERT INTO messages (id, conversation_id, sequence, role, content, "
                        "turn_status, heartbeat_at) VALUES (gen_random_uuid(), :c, :s, 'user', "
                        "'\\x00', :st, now())"
                    ),
                    {"c": conv_id, "s": seq, "st": status},
                )
        command.upgrade(db.cfg, "0158")
        with engine.connect() as conn:
            rows = conn.execute(
                T("SELECT sequence, turn_queued_at IS NOT NULL FROM messages ORDER BY sequence")
            ).all()
        assert rows == [(1, True), (2, True), (3, False)]
    finally:
        engine.dispose()
