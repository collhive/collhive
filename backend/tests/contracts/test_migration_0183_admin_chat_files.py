"""Migration 0183 - the Admin Assistant's files.

Fresh schema, the assigned test database, a real up / down / up: the ``admin_chat_files`` table,
its direction and size CHECKs, the per-conversation token uniqueness, the cascades from the
conversation (a reset) and from the message, and the downgrade that drops the table while the
conversation and its messages survive."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text

INSERT = (
    "INSERT INTO admin_chat_files (id, conversation_id, user_id, message_id, number, direction, "
    "name, content_type, size, data, expires_at) VALUES (:id, :c, :u, :m, :n, :d, 'a.zip', "
    "'application/zip', 3, '\\x010203', now() + interval '1 day')"
)


def test_up_down_up_with_checks_uniqueness_cascades_and_surviving_rows(migrated_db):
    db = migrated_db("0182")
    engine = sqlalchemy.create_engine(db.sync_url)
    user_id, conv_id, msg_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    def tables() -> set[str]:
        return set(sqlalchemy.inspect(engine).get_table_names())

    try:
        assert "admin_chat_files" not in tables()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:u, :e, 'T', :s, 'admin')"
                ),
                {"u": user_id, "e": f"{user_id}@t.test", "s": f"sub-{user_id}"},
            )
            conn.execute(
                T("INSERT INTO admin_chat_conversations (id, user_id) VALUES (:c, :u)"),
                {"c": conv_id, "u": user_id},
            )
            conn.execute(
                T(
                    "INSERT INTO admin_chat_messages "
                    "(id, conversation_id, sequence, role, content) "
                    "VALUES (:m, :c, 1, 'user', '\\x00')"
                ),
                {"m": msg_id, "c": conv_id},
            )

        command.upgrade(db.cfg, "0183")
        assert "admin_chat_files" in tables()
        cols = {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns("admin_chat_files")}
        assert cols["data"]["nullable"] is True and cols["message_id"]["nullable"] is True
        assert cols["turn_id"]["nullable"] is True
        assert cols["number"]["nullable"] is False and cols["expires_at"]["nullable"] is False

        base = {"c": conv_id, "u": user_id, "m": None}
        with engine.begin() as conn:
            conn.execute(T(INSERT), {**base, "id": uuid.uuid4(), "n": 1, "d": "upload"})
            conn.execute(
                T(INSERT), {**base, "id": uuid.uuid4(), "n": 2, "d": "download", "m": msg_id}
            )
            # A token is never reused in a conversation.
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                with conn.begin_nested():
                    conn.execute(T(INSERT), {**base, "id": uuid.uuid4(), "n": 1, "d": "upload"})
            # A direction is one of the two.
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                with conn.begin_nested():
                    conn.execute(T(INSERT), {**base, "id": uuid.uuid4(), "n": 3, "d": "sideways"})
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                with conn.begin_nested():
                    conn.execute(
                        T(INSERT.replace("'application/zip', 3,", "'application/zip', -1,")),
                        {**base, "id": uuid.uuid4(), "n": 4, "d": "upload"},
                    )
        with engine.begin() as conn:
            # Deleting the message takes its file; the pending upload stays.
            conn.execute(T("DELETE FROM admin_chat_messages WHERE id = :m"), {"m": msg_id})
            assert conn.execute(T("SELECT count(*) FROM admin_chat_files")).scalar_one() == 1
            # A reset (the conversation deleted) takes the rest.
            conn.execute(T("DELETE FROM admin_chat_conversations WHERE id = :c"), {"c": conv_id})
            assert conn.execute(T("SELECT count(*) FROM admin_chat_files")).scalar_one() == 0
            conn.execute(
                T("INSERT INTO admin_chat_conversations (id, user_id) VALUES (:c, :u)"),
                {"c": conv_id, "u": user_id},
            )

        command.downgrade(db.cfg, "0182")
        assert "admin_chat_files" not in tables()
        with engine.begin() as conn:
            assert (
                conn.execute(T("SELECT count(*) FROM admin_chat_conversations")).scalar_one() == 1
            )

        command.upgrade(db.cfg, "head")
        assert "admin_chat_files" in tables()
    finally:
        engine.dispose()
