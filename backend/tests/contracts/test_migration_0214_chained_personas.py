"""Migration 0214 - chained personas. ``system_config.chat_max_personas_per_turn`` (default 3,
CHECK 1..10) and the nullable ``messages.chain_step`` (CHECK >= 1 when set)."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command
from sqlalchemy.exc import IntegrityError

T = sqlalchemy.text


def _columns(engine, table: str) -> dict:
    return {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns(table)}


def _system_row(engine, **columns) -> None:
    names = ", ".join(["id", "platform_version", *columns])
    values = ", ".join(["1", "'t'", *(f":{c}" for c in columns)])
    with engine.begin() as conn:
        conn.execute(T("DELETE FROM system_config"))
        conn.execute(T(f"INSERT INTO system_config ({names}) VALUES ({values})"), columns)


def _message(engine, **columns) -> None:
    uid, cid = uuid.uuid4(), uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO users (id, email, display_name, role) VALUES (:i, :e, 'U', 'user')"),
            {"i": uid, "e": f"{uid}@test.local"},
        )
        conn.execute(
            T("INSERT INTO conversations (id, user_id) VALUES (:c, :u)"), {"c": cid, "u": uid}
        )
        names = ", ".join(["id", "conversation_id", "sequence", "role", "content", *columns])
        values = ", ".join(
            [":i", ":c", "1", "'assistant'", "'\\x00'::bytea", *(f":{k}" for k in columns)]
        )
        conn.execute(
            T(f"INSERT INTO messages ({names}) VALUES ({values})"),
            {"i": uuid.uuid4(), "c": cid, **columns},
        )


def test_up_down_up_adds_the_cap_with_default_3_and_a_nullable_step(migrated_db):
    db = migrated_db("0213")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "chat_max_personas_per_turn" not in _columns(engine, "system_config")
        assert "chain_step" not in _columns(engine, "messages")

        command.upgrade(db.cfg, "0214")
        cap = _columns(engine, "system_config")["chat_max_personas_per_turn"]
        assert cap["nullable"] is False
        step = _columns(engine, "messages")["chain_step"]
        assert step["nullable"] is True
        assert _columns(engine, "messages")["chain_persona_id"]["nullable"] is True
        _system_row(engine)
        with engine.connect() as conn:
            assert (
                conn.execute(T("SELECT chat_max_personas_per_turn FROM system_config")).scalar_one()
                == 3
            )

        command.downgrade(db.cfg, "0213")
        assert "chat_max_personas_per_turn" not in _columns(engine, "system_config")
        assert "chain_step" not in _columns(engine, "messages")
        assert "chain_persona_id" not in _columns(engine, "messages")

        command.upgrade(db.cfg, "0214")
        assert "chain_step" in _columns(engine, "messages")
        assert "chain_persona_id" in _columns(engine, "messages")
    finally:
        engine.dispose()


def test_the_checks_hold_the_bounds(migrated_db):
    db = migrated_db("0214")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        for good in (1, 3, 10):
            _system_row(engine, chat_max_personas_per_turn=good)
        for bad in (0, 11, -1):
            with pytest.raises(IntegrityError):
                _system_row(engine, chat_max_personas_per_turn=bad)
        for good in (None, 1, 2):
            _message(engine, chain_step=good)
        for bad in (0, -1):
            with pytest.raises(IntegrityError):
                _message(engine, chain_step=bad)
    finally:
        engine.dispose()


def test_a_deleted_persona_leaves_the_reply_with_no_persona(migrated_db):
    db = migrated_db("0214")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        persona = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T("INSERT INTO personas (id, name) VALUES (:i, :n)"),
                {"i": persona, "n": f"p-{persona}"},
            )
        _message(engine, chain_step=1, chain_persona_id=persona)
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM personas WHERE id = :i"), {"i": persona})
            assert (
                conn.execute(
                    T("SELECT chain_persona_id FROM messages WHERE chain_step = 1")
                ).scalar_one()
                is None
            )
    finally:
        engine.dispose()
