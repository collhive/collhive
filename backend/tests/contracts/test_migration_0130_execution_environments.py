"""Migration 0130 — execution environments.

In its own module rather than appended to the shared migration contract
tests (``test_migrations_part1.py`` onward), which every migration appends
to at the end of the last file. Same conventions (fresh schema, the
assigned test database, a real up/down/up).

Covers: the widened ``mcp_servers`` CHECKs (kind ``environment``, no
``base_url``), both tables' defaults and every CHECK at its bounds (read
from ``backend/constants.py``, so a constant that drifts from the
migration's frozen literal fails here), the reserved-name CHECK against
``EnvironmentBuiltinTool``, the cascades, the admin-action values, and the
downgrade (refused while an environment exists; otherwise drops both tables
and keeps the append-only audit rows).
"""

from __future__ import annotations

import json
import re
import uuid

import pytest
import sqlalchemy
from alembic import command

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    DEFAULT_ENVIRONMENT_IDLE_TIMEOUT_SECONDS,
    DEFAULT_ENVIRONMENT_MAX_INSTANCES,
    DEFAULT_ENVIRONMENT_MAX_LIFETIME_SECONDS,
    DEFAULT_ENVIRONMENT_TOOL_TIMEOUT_SECONDS,
    ENVIRONMENT_ARGV_MAX_TOKENS,
    ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS,
    ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS,
    ENVIRONMENT_MAX_INSTANCES_MAX,
    ENVIRONMENT_MAX_INSTANCES_MIN,
    ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS,
    ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS,
    ENVIRONMENT_MAX_PACKAGES,
    ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS,
    ENVIRONMENT_TOOL_TIMEOUT_MIN_SECONDS,
)

IntegrityError = sqlalchemy.exc.IntegrityError


def _server(
    conn, *, kind: str = "environment", base_url: str | None = None, named: bool = True
) -> uuid.UUID:
    """*named* False once ``mcp_servers.name`` is gone (migration 0142, head)."""
    server_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO mcp_servers (id, "
            + ("name, " if named else "")
            + "display_name, base_url, kind) "
            + "VALUES (:id, "
            + (":name, " if named else "")
            + ":display, :url, :kind)"
        ),
        {
            "id": str(server_id),
            "name": f"s-{server_id}",
            "display": f"S {server_id}",
            "url": base_url,
            "kind": kind,
        },
    )
    return server_id


def _environment(conn, *, named: bool = True, **columns) -> uuid.UUID:
    server_id = _server(conn, named=named)
    cols = ["id", *columns]
    conn.execute(
        sqlalchemy.text(
            f"INSERT INTO execution_environments ({', '.join(cols)}) "
            f"VALUES ({', '.join(':' + c for c in cols)})"
        ),
        {"id": str(server_id), **columns},
    )
    return server_id


def _tool(conn, environment_id: uuid.UUID, **overrides) -> uuid.UUID:
    tool_id = uuid.uuid4()
    values = {
        "id": str(tool_id),
        "environment_id": str(environment_id),
        "name": f"t_{tool_id.hex[:8]}",
        "input_schema": json.dumps({"type": "object", "properties": {}}),
        "argv_template": ["true"],
        "position": 0,
        **overrides,
    }
    cols = list(values)
    params = [f"CAST(:{c} AS jsonb)" if c == "input_schema" else f":{c}" for c in cols]
    conn.execute(
        sqlalchemy.text(
            f"INSERT INTO environment_tools ({', '.join(cols)}) VALUES ({', '.join(params)})"
        ),
        values,
    )
    return tool_id


def _refused(engine, fn) -> None:
    with pytest.raises(IntegrityError), engine.begin() as conn:
        fn(conn)


def _admin_action(conn, action_type: str) -> uuid.UUID:
    user_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO users (id, email, display_name, sso_subject, role) "
            "VALUES (:id, :e, 'A', :s, 'admin')"
        ),
        {"id": str(user_id), "e": f"{uuid.uuid4()}@t.local", "s": f"sub-{uuid.uuid4()}"},
    )
    action_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
            "VALUES (:id, :u, :t, 'confirmed')"
        ),
        {"id": str(action_id), "u": str(user_id), "t": action_type},
    )
    return action_id


# The built-in names as migration 0130 froze them; import_attachment joined
# the set in 0138 (its own contract test).
_BUILTINS_AT_0130 = ("session_start", "session_end", "exec", "read_file", "write_file")


def test_0130_schema_checks_cascades_and_round_trip(migrated_db):
    db = migrated_db("0129")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        # Before 0130: no 'environment' kind.
        _refused(engine, lambda c: _server(c))

        command.upgrade(db.cfg, "0130")

        # --- mcp_servers: the kind and the base_url rule ---------------------
        with engine.begin() as conn:
            _server(conn, kind="environment", base_url=None)
            _server(conn, kind="local", base_url=None)
        _refused(engine, lambda c: _server(c, kind="native_mcp", base_url=None))
        _refused(engine, lambda c: _server(c, kind="sandbox"))

        # --- execution_environments: defaults ---------------------------------
        with engine.begin() as conn:
            env_id = _environment(conn)
            row = conn.execute(
                sqlalchemy.text(
                    "SELECT base_image, packages, internet_access, exec_tool_enabled, "
                    "idle_timeout_seconds, max_lifetime_seconds, max_instances, "
                    "created_at IS NOT NULL, updated_at IS NOT NULL "
                    "FROM execution_environments WHERE id = :id"
                ),
                {"id": str(env_id)},
            ).one()
        assert tuple(row) == (
            DEFAULT_ENVIRONMENT_BASE_IMAGE,
            [],
            False,
            False,
            DEFAULT_ENVIRONMENT_IDLE_TIMEOUT_SECONDS,
            DEFAULT_ENVIRONMENT_MAX_LIFETIME_SECONDS,
            DEFAULT_ENVIRONMENT_MAX_INSTANCES,
            True,
            True,
        )

        # --- execution_environments: every CHECK at its bounds ----------------
        accepted = [
            {"idle_timeout_seconds": ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS},
            {
                "idle_timeout_seconds": ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS,
                "max_lifetime_seconds": ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS,
            },
            {
                "max_lifetime_seconds": ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS,
                "idle_timeout_seconds": ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS,
            },
            {"max_instances": ENVIRONMENT_MAX_INSTANCES_MIN},
            {"max_instances": ENVIRONMENT_MAX_INSTANCES_MAX},
            {"packages": ["python3", "g++", "libreoffice-core", "python3.12"]},
            {"packages": [f"pkg{i}" for i in range(ENVIRONMENT_MAX_PACKAGES)]},
        ]
        with engine.begin() as conn:
            for columns in accepted:
                _environment(conn, **columns)
        refused = [
            {"idle_timeout_seconds": ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS - 1},
            {
                "idle_timeout_seconds": ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS + 1,
                "max_lifetime_seconds": ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS,
            },
            {
                "max_lifetime_seconds": ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS - 1,
                "idle_timeout_seconds": ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS,
            },
            {"max_lifetime_seconds": ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS + 1},
            {"idle_timeout_seconds": 1000, "max_lifetime_seconds": 999},
            {"max_instances": ENVIRONMENT_MAX_INSTANCES_MIN - 1},
            {"max_instances": ENVIRONMENT_MAX_INSTANCES_MAX + 1},
            {"base_image": "  "},
            {"packages": ["Python3"]},
            {"packages": ["a"]},
            {"packages": ["curl", ""]},
            {"packages": ["curl", None]},
            {"packages": ["cu rl"]},
            {"packages": ["curl-"]},
            {"packages": ["curl\n"]},
            {"packages": ["curl,git"]},
            {"packages": [f"pkg{i}" for i in range(ENVIRONMENT_MAX_PACKAGES + 1)]},
        ]
        for columns in refused:
            _refused(engine, lambda c, columns=columns: _environment(c, **columns))

        # --- environment_tools: defaults, CHECKs, uniqueness ------------------
        with engine.begin() as conn:
            tool_id = _tool(conn, env_id, name="render", position=0)
            _tool(conn, env_id, name="r2", position=1, timeout_seconds=1)
            _tool(conn, env_id, name="r3", position=2, timeout_seconds=3600, read_only=True)
            _tool(conn, env_id, name="r4", position=3, argv_template=["x"] * 64)
            row = conn.execute(
                sqlalchemy.text(
                    "SELECT description, timeout_seconds, read_only, destructive "
                    "FROM environment_tools WHERE id = :id"
                ),
                {"id": str(tool_id)},
            ).one()
        assert tuple(row) == ("", DEFAULT_ENVIRONMENT_TOOL_TIMEOUT_SECONDS, False, False)
        assert ENVIRONMENT_ARGV_MAX_TOKENS == 64
        assert (ENVIRONMENT_TOOL_TIMEOUT_MIN_SECONDS, ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS) == (
            1,
            3600,
        )
        bad_tools = [
            {"name": "render", "position": 9},  # duplicate name
            {"name": "other", "position": 0},  # duplicate position
            {"name": "Render", "position": 9},
            {"name": "1x", "position": 9},
            {"name": "x" * 65, "position": 9},
            {"position": -1},
            {"argv_template": [], "position": 9},
            {"argv_template": ["a", None], "position": 9},
            {"argv_template": ["x"] * 65, "position": 9},
            {"timeout_seconds": 0, "position": 9},
            {"timeout_seconds": 3601, "position": 9},
            {"read_only": True, "destructive": True, "position": 9},
            {"input_schema": json.dumps([1]), "position": 9},
            *({"name": str(name), "position": 9} for name in _BUILTINS_AT_0130),
        ]
        for overrides in bad_tools:
            _refused(engine, lambda c, o=overrides: _tool(c, env_id, **o))

        # --- the reserved-name CHECK names exactly the built-ins ----------------
        with engine.connect() as conn:
            definition = conn.execute(
                sqlalchemy.text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conname = 'ck_environment_tools_name'"
                )
            ).scalar_one()
        assert set(re.findall(r"'([a-z_]+)'::text", definition)) == {
            str(n) for n in _BUILTINS_AT_0130
        }

        # --- admin action types -------------------------------------------------
        with engine.begin() as conn:
            kept = _admin_action(conn, "execution_environment_created")
            _admin_action(conn, "execution_environment_updated")
            _admin_action(conn, "execution_environment_deleted")

        # --- cascades: server -> sidecar -> tools -------------------------------
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM mcp_servers WHERE id = :id"), {"id": str(env_id)}
            )
            assert (
                conn.execute(
                    sqlalchemy.text(
                        "SELECT count(*) FROM environment_tools WHERE environment_id = :id"
                    ),
                    {"id": str(env_id)},
                ).scalar_one()
                == 0
            )

        # --- downgrade: refused while an environment exists ---------------------
        with pytest.raises(RuntimeError, match="execution environment"):
            command.downgrade(db.cfg, "0129")
        with engine.begin() as conn:
            conn.execute(sqlalchemy.text("DELETE FROM mcp_servers WHERE kind = 'environment'"))
        command.downgrade(db.cfg, "0129")
        inspector = sqlalchemy.inspect(engine)
        assert not {"execution_environments", "environment_tools"} & set(
            inspector.get_table_names()
        )
        _refused(engine, lambda c: _server(c))
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT action_type FROM audit_admin_actions WHERE id = :id"),
                    {"id": str(kept)},
                ).scalar_one()
                == "execution_environment_created"
            )
            _server(conn, kind="local", base_url=None)
            _admin_action(conn, "model_chain_deleted")
        _refused(engine, lambda c: _admin_action(c, "execution_environment_created"))

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            _environment(conn, named=False)
    finally:
        engine.dispose()
