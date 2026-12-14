"""Migration 0149 — the helper library: the two limit columns on
``execution_environments``, ``environment_helpers`` and
``environment_session_helper_syncs``, and the two widened CHECKs (the
built-in tool names, the admin action type).

Its own module (the 0143 test's reasoning). Fresh schema, the assigned test
database, a real up / down / up: defaults and bounds, the case-insensitive
unique name per (user, persona, environment), the CASCADEs, the CHECKs
refusing the new names at 0148 and accepting them at 0149, and the downgrade
refusing while a persona attaches a helper tool, then dropping everything.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
_TOOL = "INSERT INTO builtin_tool_settings (tool, settings) VALUES ('{}', '{{}}'::jsonb)"
_ENV_SERVER = "INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 'E', 'environment')"


def _refused(engine, sql: str, **params) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params)
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _tables(engine) -> set[str]:
    return set(sqlalchemy.inspect(engine).get_table_names())


def test_up_down_up_with_bounds_scope_cascades_and_the_widened_checks(migrated_db):
    db = migrated_db("0148")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "environment_helpers" not in _tables(engine)
        assert _refused(
            engine,
            _TOOL.format("save_helper"),
        )

        command.upgrade(db.cfg, "0149")
        columns = {
            c["name"]: c for c in sqlalchemy.inspect(engine).get_columns("execution_environments")
        }
        assert "helper_max_count" in columns and "helper_max_bytes" in columns

        server, user, persona = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T(_ENV_SERVER),
                {"i": server},
            )
            conn.execute(T("INSERT INTO execution_environments (id) VALUES (:i)"), {"i": server})
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:i, 'u@x', 'U', 's', 'user')"
                ),
                {"i": user},
            )
            conn.execute(T("INSERT INTO personas (id, name) VALUES (:i, 'P')"), {"i": persona})
            defaults = conn.execute(
                T("SELECT helper_max_count, helper_max_bytes FROM execution_environments")
            ).one()
        assert tuple(defaults) == (20, 65536)

        for column, bad in (
            ("helper_max_count", 0),
            ("helper_max_count", 101),
            ("helper_max_bytes", 1023),
            ("helper_max_bytes", 262145),
        ):
            assert _refused(engine, f"UPDATE execution_environments SET {column} = {bad}")
        for column, ok in (("helper_max_count", 100), ("helper_max_bytes", 262144)):
            assert not _refused(engine, f"UPDATE execution_environments SET {column} = {ok}")

        insert = (
            "INSERT INTO environment_helpers (id, user_id, persona_id, environment_id, name, "
            "content, byte_size) VALUES (gen_random_uuid(), :u, :p, :e, :n, '\\x00', 1)"
        )
        args = {"u": user, "p": persona, "e": server}
        assert not _refused(engine, insert, **args, n="Parse.py")
        assert _refused(engine, insert, **args, n="parse.PY")  # case-insensitive
        assert not _refused(engine, insert, **args, n="other.py")
        assert _refused(engine, insert, **args, n="  ")  # blank
        assert _refused(
            engine,
            "INSERT INTO environment_helpers (id, user_id, persona_id, environment_id, name, "
            "content, byte_size) VALUES (gen_random_uuid(), :u, :p, :e, 'neg.py', '\\x00', -1)",
            **args,
        )

        # The widened CHECKs.
        assert not _refused(
            engine,
            _TOOL.format("save_helper"),
        )
        assert not _refused(
            engine,
            _TOOL.format("delete_helper"),
        )
        assert _refused(
            engine,
            _TOOL.format("nope"),
        )
        assert not _refused(
            engine,
            "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
            "VALUES (gen_random_uuid(), :u, 'environment_helper_deleted', 'confirmed')",
            u=user,
        )

        # The sync row cascades from its session; helpers from each owner.
        session_id = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T("INSERT INTO conversations (id, user_id) VALUES (gen_random_uuid(), :u)"),
                {"u": user},
            )
            conversation = conn.execute(T("SELECT id FROM conversations")).scalar_one()
            conn.execute(
                T(
                    "INSERT INTO environment_sessions (id, environment_id, conversation_id, "
                    "user_id, definition_hash, status) VALUES (:s, :e, :c, :u, 'h', 'starting')"
                ),
                {"s": session_id, "e": server, "c": conversation, "u": user},
            )
            conn.execute(
                T(
                    "INSERT INTO environment_session_helper_syncs (session_id, persona_id, digest) "
                    "VALUES (:s, :p, 'd')"
                ),
                {"s": session_id, "p": persona},
            )
            conn.execute(T("DELETE FROM environment_sessions WHERE id = :s"), {"s": session_id})
            assert (
                conn.execute(
                    T("SELECT count(*) FROM environment_session_helper_syncs")
                ).scalar_one()
                == 0
            )
            conn.execute(T("DELETE FROM personas WHERE id = :p"), {"p": persona})
            assert conn.execute(T("SELECT count(*) FROM environment_helpers")).scalar_one() == 0

        # Downgrade refuses while a persona attaches a helper tool.
        builtin, persona2 = uuid.uuid4(), uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM builtin_tool_settings"))
            conn.execute(
                T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 'b', 'builtin')"),
                {"i": builtin},
            )
            conn.execute(T("INSERT INTO personas (id, name) VALUES (:i, 'Q')"), {"i": persona2})
            conn.execute(
                T(
                    "INSERT INTO persona_servers (persona_id, mcp_server_id, tool_names) "
                    "VALUES (:p, :s, ARRAY['save_helper'])"
                ),
                {"p": persona2, "s": builtin},
            )
        with pytest.raises(RuntimeError, match="Refusing to downgrade 0149"):
            command.downgrade(db.cfg, "0148")
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM persona_servers"))
        command.downgrade(db.cfg, "0148")
        assert not ({"environment_helpers", "environment_session_helper_syncs"} & _tables(engine))
        names = {
            c["name"] for c in sqlalchemy.inspect(engine).get_columns("execution_environments")
        }
        assert not ({"helper_max_count", "helper_max_bytes"} & names)
        assert _refused(
            engine,
            _TOOL.format("save_helper"),
        )
        assert not _refused(
            engine,
            _TOOL.format("download_file"),
        )

        command.upgrade(db.cfg, "0149")
        assert {"environment_helpers", "environment_session_helper_syncs"} <= _tables(engine)
    finally:
        engine.dispose()
