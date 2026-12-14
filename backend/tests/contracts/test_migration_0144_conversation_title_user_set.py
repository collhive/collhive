"""Migration 0144 — ``conversations.title_user_set``.

Own module (see the 0141 test's reasoning). Fresh schema, real up/down/up:
existing conversations come out not user-set; the downgrade drops the column.
"""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _columns(conn) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(conn).get_columns("conversations")}


def test_title_user_set_up_down_up(migrated_db) -> None:
    db = migrated_db("0143")
    engine = sqlalchemy.create_engine(db.sync_url)
    user_id, conv_id = uuid.uuid4(), uuid.uuid4()
    with engine.begin() as conn:
        assert "title_user_set" not in _columns(conn)
        conn.execute(
            T(
                "INSERT INTO users (id, email, display_name, sso_subject, role) "
                "VALUES (:i, :e, 'U', :s, 'user')"
            ),
            {"i": user_id, "e": f"{user_id}@t.local", "s": f"sub-{user_id}"},
        )
        conn.execute(
            T("INSERT INTO conversations (id, user_id) VALUES (:c, :u)"),
            {"c": conv_id, "u": user_id},
        )
    command.upgrade(db.cfg, "0144")
    with engine.begin() as conn:
        assert "title_user_set" in _columns(conn)
        flag = conn.execute(
            T("SELECT title_user_set FROM conversations WHERE id = :c"), {"c": conv_id}
        ).scalar_one()
        assert flag is False
    command.downgrade(db.cfg, "0143")
    with engine.begin() as conn:
        assert "title_user_set" not in _columns(conn)
    command.upgrade(db.cfg, "head")
    with engine.begin() as conn:
        assert "title_user_set" in _columns(conn)
    engine.dispose()
