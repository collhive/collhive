"""Migration 0146 — ``messages.suggested_prompt`` and the built-in tool CHECK
admitting ``suggest_next_prompt``. Fresh schema on the assigned
test database, a real up/down/up.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
_OLD = [
    "download_file",
    "list_my_skills",
    "read_my_skill",
    "create_my_skill",
    "update_my_skill",
    "delete_my_skill",
]
_INSERT = T("INSERT INTO builtin_tool_settings (tool, settings) VALUES (:t, '{}'::jsonb)")


def _refused(engine, tool: str) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(_INSERT, {"t": tool})
            conn.execute(T("DELETE FROM builtin_tool_settings"))
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _has_column(engine) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(
                T(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_name = 'messages' AND column_name = 'suggested_prompt'"
                )
            ).scalar_one()
        )


def test_up_down_up_and_a_stray_null_attachment_is_not_granted_the_new_tool(migrated_db):
    db = migrated_db("0145")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert not _has_column(engine)
        assert _refused(engine, "suggest_next_prompt")

        server_id, persona_id = uuid.uuid4(), uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 'b', 'builtin')"),
                {"i": server_id},
            )
            conn.execute(
                T("INSERT INTO personas (id, name) VALUES (:i, :n)"),
                {"i": persona_id, "n": f"p-{persona_id}"},
            )
            conn.execute(
                T(
                    "INSERT INTO persona_servers (persona_id, mcp_server_id, tool_names) "
                    "VALUES (:p, :s, NULL)"
                ),
                {"p": persona_id, "s": server_id},
            )

        command.upgrade(db.cfg, "0146")
        assert _has_column(engine)
        assert not _refused(engine, "suggest_next_prompt")
        assert _refused(engine, "not_a_tool")
        with engine.connect() as conn:
            names = conn.execute(T("SELECT tool_names FROM persona_servers")).scalar_one()
        # The rewrite pins the exact earlier list: nothing added, nothing lost.
        assert sorted(names) == sorted(_OLD)

        # The downgrade refuses while an attachment names the new tool.
        with engine.begin() as conn:
            conn.execute(T("UPDATE persona_servers SET tool_names = ARRAY['suggest_next_prompt']"))
        with pytest.raises(RuntimeError, match="Refusing to downgrade 0146"):
            command.downgrade(db.cfg, "0145")
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM persona_servers"))
        command.downgrade(db.cfg, "0145")
        assert not _has_column(engine)
        assert _refused(engine, "suggest_next_prompt")

        command.upgrade(db.cfg, "0146")
        assert _has_column(engine)
        assert not _refused(engine, "suggest_next_prompt")
    finally:
        engine.dispose()
