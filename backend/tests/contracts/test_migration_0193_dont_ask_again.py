"""Migration 0193 - Approve and don't ask again.

A real up / down / up on a private database: ``user_tool_ask_grants`` (unique per
user, server and tool; both FKs cascade), ``security_profiles.allow_dont_ask_again``
(every existing profile keeps allowing it), the two trace-event types and the
admin-action type accepted by their CHECKs (and refused before), and a downgrade that
drops the table and column while the audit CHECKs stay restorable.
"""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _constraint(engine, name: str) -> str:
    with engine.connect() as conn:
        return conn.execute(
            T("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
            {"n": name},
        ).scalar_one()


def _tables(engine) -> set[str]:
    return set(sqlalchemy.inspect(engine).get_table_names())


def _profile_columns(engine) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns("security_profiles")}


def test_up_down_up(migrated_db):
    db = migrated_db("0192")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "user_tool_ask_grants" not in _tables(engine)
        assert "allow_dont_ask_again" not in _profile_columns(engine)
        for value in ("tool_ask_granted", "tool_ask_revoked"):
            assert value not in _constraint(engine, "ck_audit_trace_events_event_type")
        assert "tool_ask_grant_revoked" not in _constraint(
            engine, "ck_audit_admin_actions_action_type"
        )

        profile_id, user_id, server_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T("INSERT INTO security_profiles (id, name) VALUES (:i, 'old profile')"),
                {"i": profile_id},
            )
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:i, :e, 'u', :s, 'user')"
                ),
                {"i": user_id, "e": f"{user_id}@t.com", "s": str(user_id)},
            )
            conn.execute(
                T(
                    "INSERT INTO mcp_servers (id, display_name, kind, base_url) "
                    "VALUES (:i, 's', 'native_mcp', 'https://s.example.com')"
                ),
                {"i": server_id},
            )

        command.upgrade(db.cfg, "0193")
        assert "user_tool_ask_grants" in _tables(engine)
        with engine.connect() as conn:
            # An existing profile keeps allowing the choice.
            assert (
                conn.execute(
                    T("SELECT allow_dont_ask_again FROM security_profiles WHERE id = :i"),
                    {"i": profile_id},
                ).scalar_one()
                is True
            )
        for value in ("tool_ask_granted", "tool_ask_revoked"):
            assert value in _constraint(engine, "ck_audit_trace_events_event_type")
        assert "tool_ask_grant_revoked" in _constraint(engine, "ck_audit_admin_actions_action_type")

        insert = T(
            "INSERT INTO user_tool_ask_grants (id, user_id, mcp_server_id, mcp_tool) "
            "VALUES (:g, :u, :s, 'write_file')"
        )
        with engine.begin() as conn:
            conn.execute(insert, {"g": uuid.uuid4(), "u": user_id, "s": server_id})
        try:
            with engine.begin() as conn:
                conn.execute(insert, {"g": uuid.uuid4(), "u": user_id, "s": server_id})
        except sqlalchemy.exc.IntegrityError:
            pass
        else:
            raise AssertionError("a second grant for the same user, server and tool was accepted")

        command.downgrade(db.cfg, "0192")
        assert "user_tool_ask_grants" not in _tables(engine)
        assert "allow_dont_ask_again" not in _profile_columns(engine)
        assert "tool_ask_granted" not in _constraint(engine, "ck_audit_trace_events_event_type")
        assert "tool_ask_grant_revoked" not in _constraint(
            engine, "ck_audit_admin_actions_action_type"
        )

        command.upgrade(db.cfg, "0193")
        assert "user_tool_ask_grants" in _tables(engine)
        with engine.begin() as conn:
            conn.execute(insert, {"g": uuid.uuid4(), "u": user_id, "s": server_id})
            # Both foreign keys cascade.
            conn.execute(T("DELETE FROM mcp_servers WHERE id = :i"), {"i": server_id})
            assert conn.execute(T("SELECT count(*) FROM user_tool_ask_grants")).scalar_one() == 0
    finally:
        engine.dispose()
