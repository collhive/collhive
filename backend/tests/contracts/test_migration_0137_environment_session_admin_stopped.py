"""Migration 0137 — ``admin_stopped`` and ``environment_session_stopped``.

Its own module (the 0130 / 0134 / 0135 / 0136 tests' reasoning). Fresh
schema, the assigned test database, a real up/down/up.
"""

from __future__ import annotations

import pytest
import sqlalchemy
from alembic import command

from backend.db.constants import (
    AdminActionType,
    EnvironmentSessionEndReason,
)

T = sqlalchemy.text
_ACTION = (
    "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
    "VALUES (gen_random_uuid(), :u, :a, 'confirmed')"
)
_ENDED = (
    "INSERT INTO environment_sessions (id, environment_id, conversation_id, user_id, "
    "definition_hash, status, ended_reason, ended_at) "
    "VALUES (:id, :e, :c, :u, 'h', 'ended', :r, now())"
)


def test_the_enums_name_the_new_values():
    assert EnvironmentSessionEndReason.ADMIN_STOPPED == "admin_stopped"
    assert AdminActionType.ENVIRONMENT_SESSION_STOPPED == "environment_session_stopped"


def test_0137_accepts_the_new_values_and_the_downgrade_follows_the_precedent(migrated_db):
    db = migrated_db("0136")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user = conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, role) VALUES "
                    "(gen_random_uuid(), 'a@x.io', 'A', 'admin') RETURNING id"
                )
            ).scalar_one()
            env = conn.execute(
                T(
                    "INSERT INTO mcp_servers (id, name, display_name, base_url) VALUES "
                    "(gen_random_uuid(), 'env', 'Env', 'http://x') RETURNING id"
                )
            ).scalar_one()
            conn.execute(T("INSERT INTO execution_environments (id) VALUES (:e)"), {"e": env})
            conv = conn.execute(
                T("INSERT INTO conversations (user_id) VALUES (:u) RETURNING id"), {"u": user}
            ).scalar_one()
        ids = {"e": env, "c": conv, "u": user}

        # Before: both new values are refused.
        with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_audit_admin_actions"):
            with engine.begin() as conn:
                conn.execute(T(_ACTION), {"u": user, "a": "environment_session_stopped"})
        with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_environment_sessions_ended"):
            with engine.begin() as conn:
                conn.execute(
                    T(_ENDED),
                    {"id": "00000000-0000-0000-0000-000000000001", "r": "admin_stopped", **ids},
                )

        command.upgrade(db.cfg, "0137")
        with engine.begin() as conn:
            conn.execute(T(_ACTION), {"u": user, "a": "environment_session_stopped"})
            conn.execute(T(_ACTION), {"u": user, "a": "execution_environment_created"})  # intact
            conn.execute(
                T(_ENDED),
                {"id": "00000000-0000-0000-0000-000000000001", "r": "admin_stopped", **ids},
            )
        with pytest.raises(
            sqlalchemy.exc.IntegrityError, match="ck_environment_sessions_ended_reason"
        ):
            with engine.begin() as conn:
                conn.execute(
                    T(_ENDED), {"id": "00000000-0000-0000-0000-000000000002", "r": "typo", **ids}
                )
        with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_audit_admin_actions"):
            with engine.begin() as conn:
                conn.execute(T(_ACTION), {"u": user, "a": "environment_session_typo"})

        command.downgrade(db.cfg, "0136")
        with engine.begin() as conn:
            # Mutable table: the row is rewritten to a value the old set names.
            reason = conn.execute(T("SELECT ended_reason FROM environment_sessions")).scalar_one()
            kept = conn.execute(
                T(
                    "SELECT count(*) FROM audit_admin_actions "
                    "WHERE action_type = 'environment_session_stopped'"
                )
            ).scalar_one()
        assert reason == "gone"
        assert kept == 1  # append-only: the old CHECK is NOT VALID, the row stays
        with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_audit_admin_actions"):
            with engine.begin() as conn:
                conn.execute(T(_ACTION), {"u": user, "a": "environment_session_stopped"})
        with pytest.raises(
            sqlalchemy.exc.IntegrityError, match="ck_environment_sessions_ended_reason"
        ):
            with engine.begin() as conn:
                conn.execute(
                    T(_ENDED),
                    {"id": "00000000-0000-0000-0000-000000000003", "r": "admin_stopped", **ids},
                )

        command.upgrade(db.cfg, "head")
    finally:
        engine.dispose()
