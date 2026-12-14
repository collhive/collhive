"""Migration 0194 - the chat automation built-in tools.

Fresh schema, the assigned test database, a real up / down / up: the built-in tool CHECK
accepts the five new names after the upgrade (and refuses them before and after the
downgrade), a stray NULL built-in attachment is pinned to the explicit earlier list (no
persona is granted the new tools), and the downgrade refuses while an attachment names one.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
_NEW = [
    "list_my_automations",
    "read_my_automation",
    "create_my_automation",
    "update_my_automation",
    "delete_my_automation",
]
_OLD_TOOLS = [
    "download_file",
    "list_my_skills",
    "read_my_skill",
    "create_my_skill",
    "update_my_skill",
    "delete_my_skill",
    "suggest_next_prompt",
    "save_helper",
    "delete_helper",
    "ask_user",
]
_INSERT_TOOL = T("INSERT INTO builtin_tool_settings (tool, settings) VALUES (:t, '{}'::jsonb)")


def _tool_refused(engine, tool: str) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(_INSERT_TOOL, {"t": tool})
            conn.execute(T("DELETE FROM builtin_tool_settings"))
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def test_up_down_up(migrated_db):
    db = migrated_db("0193")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        for tool in _NEW:
            assert _tool_refused(engine, tool)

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

        command.upgrade(db.cfg, "0194")
        for tool in _NEW:
            assert not _tool_refused(engine, tool)
        assert _tool_refused(engine, "not_a_tool")
        with engine.connect() as conn:
            names = conn.execute(T("SELECT tool_names FROM persona_servers")).scalar_one()
        # No persona is granted the new tools: the earlier list, exactly.
        assert sorted(names) == sorted(_OLD_TOOLS)

        with engine.begin() as conn:
            conn.execute(T("UPDATE persona_servers SET tool_names = ARRAY['create_my_automation']"))
        with pytest.raises(RuntimeError, match="Refusing to downgrade 0194"):
            command.downgrade(db.cfg, "0193")
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM persona_servers"))

        command.downgrade(db.cfg, "0193")
        for tool in _NEW:
            assert _tool_refused(engine, tool)
        assert not _tool_refused(engine, "ask_user")

        command.upgrade(db.cfg, "head")
        for tool in _NEW:
            assert not _tool_refused(engine, tool)
    finally:
        engine.dispose()
