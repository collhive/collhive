"""Migration 0135 — execution-environment sessions.

Its own module (the 0130 / 0134 tests' reasoning: the shared migration
contract tests are appended to at the end of one file by every migration). Fresh schema, the
assigned test database, a real up/down/up.

Covers: ``environment_sessions`` and its CHECKs (exactly one owner, the
status and end-reason sets, ended ⇔ ``ended_at`` and ``ended_reason``, a
running session names its sandbox), the two partial unique indexes on live
sessions, the FK cascades (conversation, environment), the
``system_config.environment_max_sandboxes_total`` column (default 20, CHECK
1..1000), the three new trace event types — and the downgrade removing all
of it while keeping a session trace row written before it.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

IntegrityError = sqlalchemy.exc.IntegrityError
T = sqlalchemy.text


def _world(conn) -> dict[str, uuid.UUID]:
    ids = {k: uuid.uuid4() for k in ("env", "user", "conv", "conv2", "auto", "inst", "run")}
    conn.execute(
        T(
            "INSERT INTO users (id, email, display_name, sso_subject, role) "
            "VALUES (:id, :e, 'U', :s, 'user')"
        ),
        {"id": ids["user"], "e": f"{ids['user']}@x.test", "s": str(ids["user"])},
    )
    conn.execute(
        T(
            "INSERT INTO mcp_servers (id, name, display_name, kind) "
            "VALUES (:id, :n, 'E', 'environment')"
        ),
        {"id": ids["env"], "n": f"e-{ids['env']}"},
    )
    conn.execute(T("INSERT INTO execution_environments (id) VALUES (:id)"), {"id": ids["env"]})
    for key in ("conv", "conv2"):
        conn.execute(
            T("INSERT INTO conversations (id, user_id) VALUES (:id, :u)"),
            {"id": ids[key], "u": ids["user"]},
        )
    persona = uuid.uuid4()
    conn.execute(
        T("INSERT INTO personas (id, name) VALUES (:id, :n)"), {"id": persona, "n": f"p-{persona}"}
    )
    has_persona = conn.execute(
        T(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'automations' AND column_name = 'persona_id'"
        )
    ).first()
    conn.execute(
        T(
            "INSERT INTO automations (id, user_id, display_name"
            + (", persona_id" if has_persona else "")
            + ") VALUES (:id, :u, 'A'"
            + (", :p" if has_persona else "")
            + ")"
        ),
        {"id": ids["auto"], "u": ids["user"], **({"p": persona} if has_persona else {})},
    )
    conn.execute(
        T(
            "INSERT INTO automation_instances (id, blueprint_id, user_id, status, enabled) "
            "VALUES (:id, :a, :u, 'active', true)"
        ),
        {"id": ids["inst"], "a": ids["auto"], "u": ids["user"]},
    )
    conn.execute(
        T(
            "INSERT INTO automation_runs (id, instance_id, trigger, status) "
            "VALUES (:id, :i, 'scheduled', 'running')"
        ),
        {"id": ids["run"], "i": ids["inst"]},
    )
    return ids


def _session(conn, ids, **values) -> uuid.UUID:
    row = {
        "id": uuid.uuid4(),
        "env": ids["env"],
        "conv": ids["conv"],
        "run": None,
        "user": ids["user"],
        "status": "starting",
        "reason": None,
        "ended_at": None,
        "sandbox": None,
    }
    row.update(values)
    conn.execute(
        T(
            "INSERT INTO environment_sessions (id, environment_id, conversation_id, "
            "automation_run_id, user_id, definition_hash, status, ended_reason, ended_at, "
            "sandbox_id) VALUES (:id, :env, :conv, :run, :user, 'h', :status, :reason, "
            ":ended_at, :sandbox)"
        ),
        row,
    )
    return row["id"]


def _refused(engine, fn, match: str) -> None:
    with pytest.raises(IntegrityError, match=match), engine.begin() as conn:
        fn(conn)


def _tables(engine) -> set[str]:
    return set(sqlalchemy.inspect(engine).get_table_names())


def _columns(engine, table: str) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}


def test_0135_creates_sessions_and_the_ceiling_and_round_trips(migrated_db):
    db = migrated_db("0134")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "environment_sessions" not in _tables(engine)
        assert "environment_max_sandboxes_total" not in _columns(engine, "system_config")
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO system_config (id, platform_version) VALUES (1, 't') "
                    "ON CONFLICT (id) DO NOTHING"
                )
            )

        command.upgrade(db.cfg, "0135")

        # --- the install id: generated once for the existing row ---------------
        with engine.begin() as conn:
            install = conn.execute(T("SELECT install_id FROM system_config")).scalar_one()
            assert isinstance(install, uuid.UUID) and install.int != 0
            nullable = conn.execute(
                T(
                    "SELECT is_nullable FROM information_schema.columns "
                    "WHERE table_name = 'system_config' AND column_name = 'install_id'"
                )
            ).scalar_one()
            assert nullable == "NO"

        # --- the ceiling column ------------------------------------------------
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT environment_max_sandboxes_total FROM system_config")
                ).scalar_one()
                == 20
            )
            for ok in (1, 1000):
                conn.execute(
                    T("UPDATE system_config SET environment_max_sandboxes_total = :v"), {"v": ok}
                )
        for bad in (0, 1001, -5):
            _refused(
                engine,
                lambda c, v=bad: c.execute(
                    T("UPDATE system_config SET environment_max_sandboxes_total = :v"), {"v": v}
                ),
                "ck_system_config_environment_max_sandboxes_total",
            )

        # --- the table, its CHECKs and indexes ---------------------------------
        with engine.begin() as conn:
            ids = _world(conn)
            live = _session(conn, ids)
            row = conn.execute(
                T(
                    "SELECT status, started_at, last_used_at FROM environment_sessions "
                    "WHERE id = :i"
                ),
                {"i": live},
            ).one()
            assert row.status == "starting" and row.started_at is not None
            assert row.last_used_at is not None
            # Another owner (conversation 2, the run) is fine alongside.
            _session(conn, ids, conv=ids["conv2"])
            _session(conn, ids, conv=None, run=ids["run"])

        _refused(engine, lambda c: _session(c, ids), "uq_environment_sessions_live_conversation")
        _refused(
            engine,
            lambda c: _session(c, ids, conv=None, run=ids["run"]),
            "uq_environment_sessions_live_run",
        )
        _refused(engine, lambda c: _session(c, ids, conv=None), "ck_environment_sessions_one_owner")
        _refused(
            engine,
            lambda c: _session(c, ids, conv=ids["conv2"], run=ids["run"]),
            "ck_environment_sessions_one_owner",
        )
        _refused(
            engine, lambda c: _session(c, ids, status="paused"), "ck_environment_sessions_status"
        )
        _refused(
            engine,
            lambda c: _session(c, ids, status="ended", reason="bored", ended_at="2026-01-01"),
            "ck_environment_sessions_ended_reason",
        )
        _refused(
            engine,
            lambda c: _session(c, ids, status="ended", reason="gone"),
            "ck_environment_sessions_ended",
        )
        _refused(
            engine,
            lambda c: _session(c, ids, conv=ids["conv2"], status="ended", ended_at="2026-01-01"),
            "ck_environment_sessions_ended",
        )
        _refused(
            engine,
            lambda c: c.execute(
                T("UPDATE environment_sessions SET status = 'running' WHERE id = :i"), {"i": live}
            ),
            "ck_environment_sessions_running_sandbox",
        )
        with engine.begin() as conn:
            # Ended, the owner may start again.
            conn.execute(
                T(
                    "UPDATE environment_sessions SET status = 'ended', ended_reason = 'gone', "
                    "ended_at = now() WHERE id = :i"
                ),
                {"i": live},
            )
            _session(conn, ids, status="running", sandbox="s" * 64)
            # The new trace types are accepted.
            for event in (
                "environment_session_started",
                "environment_session_ended",
                "environment_session_refused",
            ):
                conn.execute(
                    T(
                        "INSERT INTO audit_trace_events (id, audit_event_id, sequence, "
                        "event_type, actor) VALUES (gen_random_uuid(), gen_random_uuid(), 0, "
                        ":e, 'environment')"
                    ),
                    {"e": event},
                )

        # --- cascades ----------------------------------------------------------
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM conversations WHERE id = :c"), {"c": ids["conv2"]})
            assert (
                conn.execute(
                    T("SELECT count(*) FROM environment_sessions WHERE conversation_id = :c"),
                    {"c": ids["conv2"]},
                ).scalar_one()
                == 0
            )
            conn.execute(T("DELETE FROM automation_runs WHERE id = :r"), {"r": ids["run"]})
            conn.execute(T("DELETE FROM mcp_servers WHERE id = :e"), {"e": ids["env"]})
            assert conn.execute(T("SELECT count(*) FROM environment_sessions")).scalar_one() == 0

        # --- downgrade ---------------------------------------------------------
        command.downgrade(db.cfg, "0134")
        assert "environment_sessions" not in _tables(engine)
        assert "environment_max_sandboxes_total" not in _columns(engine, "system_config")
        assert "install_id" not in _columns(engine, "system_config")
        with engine.begin() as conn:
            # The rows written under 0135 survive (the old CHECK is NOT VALID) …
            assert (
                conn.execute(
                    T(
                        "SELECT count(*) FROM audit_trace_events "
                        "WHERE event_type LIKE 'environment_%'"
                    )
                ).scalar_one()
                == 3
            )
        # … and a new one is refused.
        _refused(
            engine,
            lambda c: c.execute(
                T(
                    "INSERT INTO audit_trace_events (id, audit_event_id, sequence, event_type, "
                    "actor) VALUES (gen_random_uuid(), gen_random_uuid(), 0, "
                    "'environment_session_started', 'environment')"
                )
            ),
            "ck_audit_trace_events_event_type",
        )

        command.upgrade(db.cfg, "head")
        assert "environment_sessions" in _tables(engine)
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT environment_max_sandboxes_total FROM system_config")
                ).scalar_one()
                == 20
            )
    finally:
        engine.dispose()
