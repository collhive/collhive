"""Migration 0145 — ``audit_tool_call_steps.environment_session_id`` and the
sandbox View page's two partial indexes.

Its own module (the 0130 / 0137 tests' reasoning). Fresh schema, the assigned
test database, a real up/down/up, and the queries the page runs checked
against the indexes with ``EXPLAIN`` (sequential scans disabled, since a test
table is too small for the planner to prefer an index on its own).
"""

from __future__ import annotations

import sqlalchemy
from alembic import command

T = sqlalchemy.text
_STEP = (
    "INSERT INTO audit_tool_call_steps (id, audit_tool_call_id, position, skill_group, "
    "mcp_server, mcp_tool, status, response_summary, latency_ms, environment_session_id) "
    "VALUES (gen_random_uuid(), gen_random_uuid(), 0, 'p', 'Env', 'exec', 'success', 'ok', 1, "
)


_LEGACY_STEP = (
    "INSERT INTO audit_tool_call_steps (id, audit_tool_call_id, position, skill_group, "
    "mcp_server, mcp_tool, status, response_summary, latency_ms) "
    "VALUES (gen_random_uuid(), gen_random_uuid(), 0, 'p', 'Env', 'exec', 'success', 'ok', 1)"
)


def _indexes(conn) -> set[str]:
    return set(
        conn.execute(
            T(
                "SELECT indexname FROM pg_indexes WHERE indexname IN "
                "('ix_audit_tool_call_steps_environment_session_id', "
                "'ix_audit_trace_events_env_file_session', 'ix_environment_sessions_ended_at')"
            )
        ).scalars()
    )


def _plan(conn, sql: str) -> str:
    conn.execute(T("SET LOCAL enable_seqscan = off"))
    return "\n".join(conn.execute(T("EXPLAIN " + sql)).scalars())


def test_0145_adds_the_column_and_indexes_and_round_trips(migrated_db):
    db = migrated_db("0144")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            assert _indexes(conn) == set()
            conn.execute(T(_LEGACY_STEP))
            user = conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, role) VALUES "
                    "(gen_random_uuid(), 'a@x.io', 'A', 'admin') RETURNING id"
                )
            ).scalar_one()
            env = conn.execute(
                T(
                    "INSERT INTO mcp_servers (id, display_name, base_url) VALUES "
                    "(gen_random_uuid(), 'Env', 'http://x') RETURNING id"
                )
            ).scalar_one()
            conn.execute(T("INSERT INTO execution_environments (id) VALUES (:e)"), {"e": env})
            conv = conn.execute(
                T("INSERT INTO conversations (user_id) VALUES (:u) RETURNING id"), {"u": user}
            ).scalar_one()
            sid = conn.execute(
                T(
                    "INSERT INTO environment_sessions (id, environment_id, conversation_id, "
                    "user_id, definition_hash, status, ended_reason, ended_at) "
                    "VALUES (gen_random_uuid(), :e, :c, :u, 'h', 'ended', 'gone', now()) "
                    "RETURNING id"
                ),
                {"e": env, "c": conv, "u": user},
            ).scalar_one()

        command.upgrade(db.cfg, "0145")
        with engine.begin() as conn:
            assert len(_indexes(conn)) == 3
            # The pre-migration row has NULL: the page's fallback covers it.
            assert (
                conn.execute(
                    T("SELECT environment_session_id FROM audit_tool_call_steps")
                ).scalar_one()
                is None
            )
            conn.execute(T(_STEP + ":s)"), {"s": sid})
            # Deleting the session keeps the step row (SET NULL).
            conn.execute(T("DELETE FROM environment_sessions WHERE id = :s"), {"s": sid})
            assert (
                conn.execute(
                    T(
                        "SELECT count(*) FROM audit_tool_call_steps "
                        "WHERE environment_session_id IS NULL"
                    )
                ).scalar_one()
                == 2
            )

        with engine.begin() as conn:
            plan = _plan(
                conn,
                "SELECT 1 FROM audit_trace_events WHERE event_type IN "
                "('environment_file_in', 'environment_file_out') AND event_type = "
                "'environment_file_in' AND (payload->>'session_id') = 'x'",
            )
            assert "ix_audit_trace_events_env_file_session" in plan, plan
        with engine.begin() as conn:
            plan = _plan(
                conn,
                "SELECT 1 FROM environment_sessions WHERE status = 'ended' "
                "AND ended_at >= now() - interval '30 days' ORDER BY ended_at DESC",
            )
            assert "ix_environment_sessions_ended_at" in plan, plan
        with engine.begin() as conn:
            plan = _plan(
                conn,
                "SELECT 1 FROM audit_tool_call_steps WHERE environment_session_id = "
                "gen_random_uuid()",
            )
            assert "ix_audit_tool_call_steps_environment_session_id" in plan, plan

        command.downgrade(db.cfg, "0144")
        with engine.begin() as conn:
            assert _indexes(conn) == set()
            columns = set(
                conn.execute(
                    T(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'audit_tool_call_steps'"
                    )
                ).scalars()
            )
            assert "environment_session_id" not in columns
        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert len(_indexes(conn)) == 3
    finally:
        engine.dispose()
