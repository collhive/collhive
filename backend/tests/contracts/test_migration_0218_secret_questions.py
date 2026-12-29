"""Migration 0218 - secret questions.

A real up / down / up on a private database: ``messages.secret_answers`` (BYTEA, NULL for every
existing message) and ``security_profiles.allow_secret_questions`` (every existing profile keeps
allowing secret questions), and a downgrade that drops both.
"""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _columns(engine, table: str) -> dict[str, dict]:
    return {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns(table)}


def test_up_down_up(migrated_db):
    db = migrated_db("0217")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "secret_answers" not in _columns(engine, "messages")
        assert "allow_secret_questions" not in _columns(engine, "security_profiles")
        assert "offered_model_code" not in _columns(engine, "environment_sessions")
        profile_id = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T("INSERT INTO security_profiles (id, name) VALUES (:i, 'old profile')"),
                {"i": profile_id},
            )

        command.upgrade(db.cfg, "0218")
        messages = _columns(engine, "messages")
        assert messages["secret_answers"]["nullable"] is True
        assert str(messages["secret_answers"]["type"]).upper() == "BYTEA"
        flag = _columns(engine, "security_profiles")["allow_secret_questions"]
        assert flag["nullable"] is False
        with engine.connect() as conn:
            assert (
                conn.execute(
                    T("SELECT allow_secret_questions FROM security_profiles WHERE id = :i"),
                    {"i": profile_id},
                ).scalar_one()
                is True
            )

        sessions = _columns(engine, "environment_sessions")
        assert sessions["offered_model_code"]["nullable"] is False
        assert "false" in str(sessions["offered_model_code"]["default"])

        command.downgrade(db.cfg, "0217")
        assert "offered_model_code" not in _columns(engine, "environment_sessions")
        assert "secret_answers" not in _columns(engine, "messages")
        assert "allow_secret_questions" not in _columns(engine, "security_profiles")

        command.upgrade(db.cfg, "0218")
        assert "secret_answers" in _columns(engine, "messages")
        assert "allow_secret_questions" in _columns(engine, "security_profiles")
    finally:
        engine.dispose()
