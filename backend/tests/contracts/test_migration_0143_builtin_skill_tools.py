"""Migration 0143 — the built-in tool CHECK admits the chat skill tools.
Its own module (see the 0142 test's reasoning). Fresh schema,
the assigned test database, a real up/down: the CHECK refuses the new names
at 0142 and accepts them at 0143; the downgrade restores the old set, and
refuses while a persona attachment names one of the five.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
_INSERT = T("INSERT INTO builtin_tool_settings (tool, settings) VALUES (:t, '{}'::jsonb)")


def _refused(engine, tool: str) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(_INSERT, {"t": tool})
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def test_the_check_widens_and_the_downgrade_refuses_while_a_tool_is_attached(migrated_db):
    db = migrated_db("0142")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert _refused(engine, "create_my_skill")
        command.upgrade(db.cfg, "0143")
        for tool in (
            "list_my_skills",
            "read_my_skill",
            "create_my_skill",
            "update_my_skill",
            "delete_my_skill",
        ):
            assert not _refused(engine, tool)
        assert _refused(engine, "not_a_tool")

        server_id, persona_id = uuid.uuid4(), uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM builtin_tool_settings"))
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
                    "VALUES (:p, :s, ARRAY['create_my_skill'])"
                ),
                {"p": persona_id, "s": server_id},
            )
        with pytest.raises(RuntimeError, match="Refusing to downgrade 0143"):
            command.downgrade(db.cfg, "0142")
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM persona_servers"))
        command.downgrade(db.cfg, "0142")
        assert _refused(engine, "create_my_skill")
        assert not _refused(engine, "download_file")
    finally:
        engine.dispose()


def test_null_builtin_attachments_become_the_pre_builtin_tools_list(migrated_db):
    """A NULL ``tool_names`` of the built-in server becomes the
    literal ['download_file'] (not the live registry); another kind's NULL
    and an explicit list are untouched."""
    db = migrated_db("0142")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        builtin_id, native_id = uuid.uuid4(), uuid.uuid4()
        p_null, p_native, p_list = (uuid.uuid4() for _ in range(3))
        with engine.begin() as conn:
            conn.execute(
                T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 'b', 'builtin')"),
                {"i": builtin_id},
            )
            conn.execute(
                T(
                    "INSERT INTO mcp_servers (id, display_name, kind, base_url) "
                    "VALUES (:i, 'n', 'native_mcp', 'https://e.example/mcp')"
                ),
                {"i": native_id},
            )
            for pid in (p_null, p_native, p_list):
                conn.execute(
                    T("INSERT INTO personas (id, name) VALUES (:i, :n)"),
                    {"i": pid, "n": f"p-{pid}"},
                )
            ins = T(
                "INSERT INTO persona_servers (persona_id, mcp_server_id, tool_names) "
                "VALUES (:p, :s, CAST(:t AS text[]))"
            )
            conn.execute(ins, {"p": p_null, "s": builtin_id, "t": None})
            conn.execute(ins, {"p": p_native, "s": native_id, "t": None})
            conn.execute(ins, {"p": p_list, "s": builtin_id, "t": ["download_file"]})
        command.upgrade(db.cfg, "0143")
        with engine.begin() as conn:
            rows = {
                r[0]: r[1]
                for r in conn.execute(T("SELECT persona_id, tool_names FROM persona_servers"))
            }
        assert rows[p_null] == ["download_file"]
        assert rows[p_native] is None
        assert rows[p_list] == ["download_file"]
        command.downgrade(db.cfg, "0142")
        with engine.begin() as conn:
            kept = conn.execute(
                T("SELECT tool_names FROM persona_servers WHERE persona_id = :p"), {"p": p_null}
            ).scalar_one()
        assert kept == ["download_file"]
    finally:
        engine.dispose()
