"""Migration 0134 — structured argv templates.

Its own module (the 0130 test's reasoning: the shared migration contract
tests are appended to at the end of one file by every migration). Fresh schema, the
assigned test database, a real up/down/up.

Covers: every stored ``TEXT[]`` token becomes the identical JSON string, in
order (braces, quotes, backslashes, commas, an empty token, non-ASCII);
the rewritten ``ck_environment_tools_argv_template`` (array of strings and
objects, a string first, 1..64 tokens counting every group's); the
downgrade refused while a group exists, and otherwise restoring the
identical ``TEXT[]`` with the old CHECK.
"""

from __future__ import annotations

import json
import uuid

import pytest
import sqlalchemy
from alembic import command

from backend.constants import ENVIRONMENT_ARGV_MAX_TOKENS

IntegrityError = sqlalchemy.exc.IntegrityError

# Tokens a careless conversion (array_to_string / a split / a cast through
# text) would alter.
_STORED: list[list[str]] = [
    ["true"],
    ["blender", "-b", "{scene}", "--render-frame={frame}"],
    ["sh", "a,b", 'say "hi"', "back\\slash", "{{literal}}", "", "naïve ✓", "a b|c;d"],
    ["x", *[f"t{i}" for i in range(ENVIRONMENT_ARGV_MAX_TOKENS - 1)]],
]


def _environment(conn) -> uuid.UUID:
    env_id = uuid.uuid4()
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO mcp_servers (id, name, display_name, kind) "
            "VALUES (:id, :name, 'E', 'environment')"
        ),
        {"id": str(env_id), "name": f"e-{env_id}"},
    )
    conn.execute(
        sqlalchemy.text("INSERT INTO execution_environments (id) VALUES (:id)"),
        {"id": str(env_id)},
    )
    return env_id


def _tool(conn, env_id: uuid.UUID, position: int, argv, *, as_jsonb: bool) -> uuid.UUID:
    tool_id = uuid.uuid4()
    argv_sql = "CAST(:argv AS jsonb)" if as_jsonb else ":argv"
    conn.execute(
        sqlalchemy.text(
            "INSERT INTO environment_tools "
            "(id, environment_id, name, input_schema, argv_template, position) "
            f"VALUES (:id, :env, :name, CAST(:schema AS jsonb), {argv_sql}, :position)"
        ),
        {
            "id": str(tool_id),
            "env": str(env_id),
            "name": f"t_{tool_id.hex[:8]}",
            "schema": json.dumps({"type": "object", "properties": {}}),
            "argv": json.dumps(argv) if as_jsonb else argv,
            "position": position,
        },
    )
    return tool_id


def _templates(conn, ids: list[uuid.UUID]) -> list:
    return [
        conn.execute(
            sqlalchemy.text("SELECT argv_template FROM environment_tools WHERE id = :id"),
            {"id": str(i)},
        ).scalar_one()
        for i in ids
    ]


def _column_type(engine) -> str:
    with engine.connect() as conn:
        return conn.execute(
            sqlalchemy.text(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name = 'environment_tools' AND column_name = 'argv_template'"
            )
        ).scalar_one()


def _refused(engine, fn) -> None:
    with pytest.raises(IntegrityError), engine.begin() as conn:
        fn(conn)


def test_0134_converts_tokens_identically_checks_the_shape_and_round_trips(migrated_db):
    db = migrated_db("0133")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            env_id = _environment(conn)
            ids = [_tool(conn, env_id, k, argv, as_jsonb=False) for k, argv in enumerate(_STORED)]
        assert _column_type(engine) == "ARRAY"

        command.upgrade(db.cfg, "0134")

        # --- the conversion: identical string tokens, in order ---------------
        assert _column_type(engine) == "jsonb"
        with engine.begin() as conn:
            assert _templates(conn, ids) == _STORED
            kinds = conn.execute(
                sqlalchemy.text(
                    "SELECT DISTINCT jsonb_typeof(item) FROM environment_tools, "
                    "jsonb_array_elements(argv_template) AS item"
                )
            ).scalars()
            assert set(kinds) == {"string"}

        # --- the new CHECK ----------------------------------------------------
        half = ENVIRONMENT_ARGV_MAX_TOKENS // 2
        accepted = [
            ["convert", "{input}", {"when": "quality", "tokens": ["-quality", "{quality}"]}],
            ["x", *["a"] * (half - 1), {"when": "f", "tokens": ["b"] * half}],
        ]
        with engine.begin() as conn:
            group_ids = [
                _tool(conn, env_id, 10 + k, argv, as_jsonb=True) for k, argv in enumerate(accepted)
            ]
            assert _templates(conn, group_ids) == accepted
        refused = [
            [],
            {"not": "a list"},
            "x",
            [{"when": "f", "tokens": ["ls"]}],  # a group as the program
            [3],
            ["x", 3],
            ["x", None],
            ["x", ["nested", "array"]],
            ["x", *["a"] * (half - 1), {"when": "f", "tokens": ["b"] * (half + 1)}],
            ["x", *["a"] * ENVIRONMENT_ARGV_MAX_TOKENS],
        ]
        for argv in refused:
            _refused(engine, lambda c, a=argv: _tool(c, env_id, 99, a, as_jsonb=True))

        # --- downgrade: refused while a group exists ---------------------------
        with pytest.raises(RuntimeError, match="only when"):
            command.downgrade(db.cfg, "0133")
        assert _column_type(engine) == "jsonb"
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "DELETE FROM environment_tools WHERE id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"ids": [str(i) for i in group_ids]},
            )
        command.downgrade(db.cfg, "0133")
        assert _column_type(engine) == "ARRAY"
        with engine.begin() as conn:
            assert _templates(conn, ids) == _STORED
        # The old CHECK is back.
        _refused(engine, lambda c: _tool(c, env_id, 99, [], as_jsonb=False))
        _refused(engine, lambda c: _tool(c, env_id, 99, ["a", None], as_jsonb=False))

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert _templates(conn, ids) == _STORED
    finally:
        engine.dispose()
