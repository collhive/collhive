"""Migration 0172 - the rolling conversation summary.

Fresh schema, the assigned test database, a real up / down / up: the new
conversation and admin-conversation columns, the pair CHECKs, the switch
(default on, for the existing singleton row too) and the cap (default 2000,
CHECK > 0), the ``summary`` model list in ``system_model_entries`` and the two
trace event types; the downgrade drops all of it while rows survive."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
TRACE_CHECK = "ck_audit_trace_events_event_type"
SETTING_CHECK = "ck_system_model_entries_setting"


def test_up_down_up_with_defaults_checks_and_surviving_rows(migrated_db):
    db = migrated_db("0171")
    engine = sqlalchemy.create_engine(db.sync_url)

    def columns(table: str) -> dict[str, dict]:
        return {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns(table)}

    def checks(table: str) -> set[str]:
        return {c["name"] for c in sqlalchemy.inspect(engine).get_check_constraints(table)}

    def constraint_text(name: str) -> str:
        with engine.begin() as conn:
            return conn.execute(
                T("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
                {"n": name},
            ).scalar_one()

    user_id, conv_id, admin_conv_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        assert "rolling_summary" not in columns("conversations")
        assert "conversation_summarised" not in constraint_text(TRACE_CHECK)
        assert "'summary'" not in constraint_text(SETTING_CHECK)
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO system_config (id, platform_version) "
                    "SELECT 1, '0.0.0' WHERE NOT EXISTS (SELECT 1 FROM system_config)"
                )
            )
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:u, :e, 'T', :s, 'user')"
                ),
                {"u": user_id, "e": f"{user_id}@t.test", "s": f"sub-{user_id}"},
            )
            conn.execute(
                T("INSERT INTO conversations (id, user_id) VALUES (:c, :u)"),
                {"c": conv_id, "u": user_id},
            )
            conn.execute(
                T("INSERT INTO admin_chat_conversations (id, user_id) VALUES (:c, :u)"),
                {"c": admin_conv_id, "u": user_id},
            )

        command.upgrade(db.cfg, "0172")
        convs = columns("conversations")
        for name in (
            "rolling_summary",
            "summary_through_sequence",
            "summary_marker_sequence",
            "summary_updated_at",
        ):
            assert convs[name]["nullable"] is True
        for name in ("rolling_summary", "summary_through_sequence"):
            assert columns("admin_chat_conversations")[name]["nullable"] is True
        assert "ck_conversations_summary_pair" in checks("conversations")
        assert "ck_admin_chat_conversations_summary_pair" in checks("admin_chat_conversations")
        cfg_cols = columns("system_config")
        assert cfg_cols["summarise_older_messages"]["nullable"] is False
        assert cfg_cols["summary_max_tokens"]["nullable"] is False
        assert "ck_system_config_summary_max_tokens" in checks("system_config")
        assert "conversation_summarised" in constraint_text(TRACE_CHECK)
        assert "conversation_summary_failed" in constraint_text(TRACE_CHECK)
        assert "'summary'" in constraint_text(SETTING_CHECK)

        with engine.begin() as conn:
            # An upgraded install keeps summarising on, with the 2,000 token cap.
            row = conn.execute(
                T("SELECT summarise_older_messages, summary_max_tokens FROM system_config")
            ).one()
            assert row.summarise_older_messages is True and row.summary_max_tokens == 2000
            for cap in (0, -1):
                with pytest.raises(sqlalchemy.exc.IntegrityError):
                    with conn.begin_nested():
                        conn.execute(
                            T("UPDATE system_config SET summary_max_tokens = :v"), {"v": cap}
                        )
            # The summary and its cursor live and die together.
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                with conn.begin_nested():
                    conn.execute(
                        T("UPDATE conversations SET summary_through_sequence = 3 WHERE id = :c"),
                        {"c": conv_id},
                    )
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                with conn.begin_nested():
                    conn.execute(
                        T(
                            "UPDATE admin_chat_conversations SET rolling_summary = '\\x00' "
                            "WHERE id = :c"
                        ),
                        {"c": admin_conv_id},
                    )
            conn.execute(
                T(
                    "UPDATE conversations SET rolling_summary = '\\x00', "
                    "summary_through_sequence = 3 WHERE id = :c"
                ),
                {"c": conv_id},
            )

        command.downgrade(db.cfg, "0171")
        assert "rolling_summary" not in columns("conversations")
        assert "rolling_summary" not in columns("admin_chat_conversations")
        assert "summary_max_tokens" not in columns("system_config")
        assert "summarise_older_messages" not in columns("system_config")
        assert "ck_conversations_summary_pair" not in checks("conversations")
        assert "conversation_summarised" not in constraint_text(TRACE_CHECK)
        assert "'summary'" not in constraint_text(SETTING_CHECK)
        with engine.begin() as conn:
            assert conn.execute(T("SELECT count(*) FROM system_config")).scalar_one() == 1
            assert conn.execute(T("SELECT count(*) FROM conversations")).scalar_one() == 1

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            row = conn.execute(
                T("SELECT summarise_older_messages, summary_max_tokens FROM system_config")
            ).one()
            assert row.summarise_older_messages is True and row.summary_max_tokens == 2000
    finally:
        engine.dispose()
