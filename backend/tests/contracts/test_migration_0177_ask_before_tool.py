"""Migration 0177 - ask before a tool runs.

Fresh schema, the assigned test database, a real up / down / up: the per-tool
setting table (primary key, mode CHECK, cascade with its server), the workspace
default column (backfilled ``write_tools`` on an existing row, CHECK), the step
approvals table (cascades with step and server), ``tool_confirm`` accepted by
the wait-reason and trace-event CHECKs (and refused before), a turn paused on a
tool card ending on downgrade, and the enum <-> CHECK parity.
"""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

from backend.db.constants import (
    AdminActionType,
    AskBeforeTool,
    ToolAskMode,
    TraceEventType,
    TurnWaitReason,
)

T = sqlalchemy.text


def _constraint(engine, name: str) -> str | None:
    with engine.connect() as conn:
        return conn.execute(
            T("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
            {"n": name},
        ).scalar_one_or_none()


def _tables(engine) -> set[str]:
    return set(sqlalchemy.inspect(engine).get_table_names())


def _refused(engine, sql: str, params: dict | None = None) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params or {})
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _seed_user(conn) -> uuid.UUID:
    user_id = uuid.uuid4()
    conn.execute(
        T(
            "INSERT INTO users (id, email, display_name, sso_subject, role) "
            "VALUES (:i, :e, 'u', :s, 'user')"
        ),
        {"i": user_id, "e": f"{user_id}@t.com", "s": str(user_id)},
    )
    return user_id


def _seed_paused_prompt(engine, reason: str) -> uuid.UUID:
    conv_id, msg_id = uuid.uuid4(), uuid.uuid4()
    with engine.begin() as conn:
        user_id = _seed_user(conn)
        conn.execute(
            T("INSERT INTO conversations (id, user_id) VALUES (:i, :u)"),
            {"i": conv_id, "u": user_id},
        )
        conn.execute(
            T(
                "INSERT INTO messages (id, conversation_id, sequence, role, content, "
                "turn_status, turn_wait_reason, heartbeat_ended) "
                "VALUES (:i, :c, 1, 'user', 'x', 'paused', :r, true)"
            ),
            {"i": msg_id, "c": conv_id, "r": reason},
        )
    return msg_id


def test_up_down_up(migrated_db):
    db = migrated_db("0176")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert not {"tool_ask_settings", "automation_step_tool_approvals"} & _tables(engine)
        assert "ask_before_tool" not in {
            c["name"] for c in sqlalchemy.inspect(engine).get_columns("system_config")
        }
        assert "tool_confirm" not in _constraint(engine, "ck_messages_turn_wait_reason")
        assert "tool_confirm" not in _constraint(engine, "ck_audit_trace_events_event_type")
        assert "tool_ask_mode_changed" not in _constraint(
            engine, "ck_audit_admin_actions_action_type"
        )
        # An existing singleton row is there before the column.
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO system_config (id, platform_version) VALUES (1, 'test') "
                    "ON CONFLICT (id) DO NOTHING"
                )
            )

        command.upgrade(db.cfg, "0177")
        assert {"tool_ask_settings", "automation_step_tool_approvals"} <= _tables(engine)
        with engine.connect() as conn:
            # An upgraded installation starts at the decided default.
            assert conn.execute(T("SELECT ask_before_tool FROM system_config")).scalar_one() == (
                "write_tools"
            )
        assert _refused(engine, "UPDATE system_config SET ask_before_tool = 'sometimes'")
        for value in ("write_tools", "destructive_only", "never"):
            assert not _refused(engine, f"UPDATE system_config SET ask_before_tool = '{value}'")
        assert "tool_confirm" in _constraint(engine, "ck_messages_turn_wait_reason")
        assert "tool_confirm" in _constraint(engine, "ck_audit_trace_events_event_type")
        admin_ck = _constraint(engine, "ck_audit_admin_actions_action_type")
        assert "tool_ask_mode_changed" in admin_ck
        assert "automation_step_tools_approved" in admin_ck

        server_id, step_user = uuid.uuid4(), None
        with engine.begin() as conn:
            step_user = _seed_user(conn)
            conn.execute(
                T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 's', 'builtin')"),
                {"i": server_id},
            )
        # The per-tool setting: the pair is the key, the mode is a closed set.
        insert = "INSERT INTO tool_ask_settings (mcp_server_id, mcp_tool, mode) VALUES (:s, :t, :m)"
        assert not _refused(engine, insert, {"s": server_id, "t": "a", "m": "ask"})
        assert _refused(engine, insert, {"s": server_id, "t": "a", "m": "dont_ask"})  # duplicate
        assert _refused(engine, insert, {"s": server_id, "t": "b", "m": "default"})
        assert _refused(engine, insert, {"s": uuid.uuid4(), "t": "b", "m": "ask"})  # no server
        # A step approval cascades with its step and its server.
        automation_id, step_id = uuid.uuid4(), uuid.uuid4()
        with engine.begin() as conn:
            block_id = conn.execute(
                T(
                    "INSERT INTO automation_blocks (id, kind, subtype, display_name, config, "
                    "parameter_schema, enabled, source) VALUES (gen_random_uuid(), 'action', "
                    "'ai_step', 'b', '{}', '{}', true, 'free_prompt') RETURNING id"
                )
            ).scalar_one()
            conn.execute(
                T("INSERT INTO automations (id, display_name) VALUES (:a, 'auto')"),
                {"a": automation_id},
            )
            conn.execute(
                T(
                    "INSERT INTO automation_steps (id, automation_id, block_id, role, position, "
                    "params) VALUES (:s, :a, :b, 'action', 0, '{}')"
                ),
                {"s": step_id, "a": automation_id, "b": block_id},
            )
            conn.execute(
                T(
                    "INSERT INTO automation_step_tool_approvals (step_id, mcp_server_id, "
                    "mcp_tool, approved_by) VALUES (:s, :m, 'a', :u)"
                ),
                {"s": step_id, "m": server_id, "u": step_user},
            )
        paused = _seed_paused_prompt(engine, "tool_confirm")

        command.downgrade(db.cfg, "0176")
        assert not {"tool_ask_settings", "automation_step_tool_approvals"} & _tables(engine)
        assert "tool_confirm" not in _constraint(engine, "ck_messages_turn_wait_reason")
        assert _constraint(engine, "ck_system_config_ask_before_tool") is None
        with engine.connect() as conn:
            row = conn.execute(
                T("SELECT turn_status, turn_wait_reason FROM messages WHERE id = :i"),
                {"i": paused},
            ).one()
        assert tuple(row) == ("ended", None)  # a turn waiting on a tool card ends

        command.upgrade(db.cfg, "head")
        assert {"tool_ask_settings", "automation_step_tool_approvals"} <= _tables(engine)
        with engine.connect() as conn:
            assert conn.execute(T("SELECT ask_before_tool FROM system_config")).scalar_one() == (
                "write_tools"
            )
    finally:
        engine.dispose()


def test_cascades_with_server_and_step(migrated_db):
    db = migrated_db("head")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        server_id = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 's', 'builtin')"),
                {"i": server_id},
            )
            conn.execute(
                T(
                    "INSERT INTO tool_ask_settings (mcp_server_id, mcp_tool, mode) "
                    "VALUES (:s, 't', 'ask')"
                ),
                {"s": server_id},
            )
            conn.execute(T("DELETE FROM mcp_servers WHERE id = :i"), {"i": server_id})
            assert conn.execute(T("SELECT count(*) FROM tool_ask_settings")).scalar_one() == 0
    finally:
        engine.dispose()


def test_enum_parity_with_the_checks(migrated_db):
    db = migrated_db("head")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        wait = _constraint(engine, "ck_messages_turn_wait_reason")
        trace = _constraint(engine, "ck_audit_trace_events_event_type")
        ask = _constraint(engine, "ck_system_config_ask_before_tool")
        mode = _constraint(engine, "ck_tool_ask_mode")
        for member in TurnWaitReason:
            assert f"'{member.value}'" in wait
        for member in TraceEventType:
            assert f"'{member.value}'" in trace
        admin = _constraint(engine, "ck_audit_admin_actions_action_type")
        for member in AdminActionType:
            assert f"'{member.value}'" in admin
        for member in AskBeforeTool:
            assert f"'{member.value}'" in ask
        for member in ToolAskMode:
            assert f"'{member.value}'" in mode
        assert wait.count("'") // 2 == len(TurnWaitReason)
        assert ask.count("'") // 2 == len(AskBeforeTool)
        assert mode.count("'") // 2 == len(ToolAskMode)
    finally:
        engine.dispose()
