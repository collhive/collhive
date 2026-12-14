"""Migration 0196 - the ``suggest_save_as`` tool and the stored chip.

Fresh schema, the assigned test database, a real up / down / up: the built-in tool CHECK
accepts the new name after the upgrade (and refuses it before and after the downgrade),
``messages.save_as_suggestion`` exists exactly while upgraded, a stray NULL built-in
attachment is pinned to the explicit earlier list (no persona is granted the new tool),
and the downgrade refuses while an attachment names it.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
_NEW = "suggest_save_as"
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
    "list_my_automations",
    "read_my_automation",
    "create_my_automation",
    "update_my_automation",
    "delete_my_automation",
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


def _has_column(engine) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(
                T(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_name = 'messages' AND column_name = 'save_as_suggestion'"
                )
            ).scalar_one()
        )


def test_up_down_up(migrated_db):
    db = migrated_db("0195")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert _tool_refused(engine, _NEW)
        assert not _has_column(engine)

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

        command.upgrade(db.cfg, "0196")
        assert not _tool_refused(engine, _NEW)
        assert _tool_refused(engine, "not_a_tool")
        assert _has_column(engine)
        with engine.connect() as conn:
            names = conn.execute(T("SELECT tool_names FROM persona_servers")).scalar_one()
        # No persona is granted the new tool: the earlier list, exactly.
        assert sorted(names) == sorted(_OLD_TOOLS)

        with engine.begin() as conn:
            conn.execute(T("UPDATE persona_servers SET tool_names = ARRAY['suggest_save_as']"))
        with pytest.raises(RuntimeError, match="Refusing to downgrade 0196"):
            command.downgrade(db.cfg, "0195")
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM persona_servers"))

        command.downgrade(db.cfg, "0195")
        assert _tool_refused(engine, _NEW)
        assert not _tool_refused(engine, "ask_user")
        assert not _has_column(engine)

        command.upgrade(db.cfg, "head")
        assert not _tool_refused(engine, _NEW)
        assert _has_column(engine)
    finally:
        engine.dispose()
