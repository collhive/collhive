"""Migration 0223 - Improve my prompt.

A real up / down / up on a private database: ``audit_tool_calls.prompt_improvement`` (NOT NULL,
false for every existing row, so a row written before the migration is an ordinary turn) and the
``prompt_improvement`` value of ``ck_system_model_entries_setting``; the downgrade drops the
column, deletes the new setting's list and puts the old CHECK back, while the audit rows stay.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
SETTING_CHECK = "ck_system_model_entries_setting"


def test_up_down_up(migrated_db):
    db = migrated_db("0222")
    engine = sqlalchemy.create_engine(db.sync_url)

    def columns(table: str) -> dict[str, dict]:
        return {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns(table)}

    def setting_check() -> str:
        with engine.begin() as conn:
            return conn.execute(
                T("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
                {"n": SETTING_CHECK},
            ).scalar_one()

    user_id, event_id, model_id, provider_id = (uuid.uuid4() for _ in range(4))
    try:
        assert "prompt_improvement" not in columns("audit_tool_calls")
        assert "prompt_improvement" not in setting_check()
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
                T(
                    "INSERT INTO audit_tool_calls (id, user_id, user_role, status) "
                    "VALUES (:i, :u, 'user', 'success')"
                ),
                {"i": event_id, "u": user_id},
            )
            conn.execute(
                T(
                    "INSERT INTO llm_providers (id, kind, name, base_url) "
                    "VALUES (:p, 'openai_compatible', :n, 'https://example.com')"
                ),
                {"p": provider_id, "n": f"p-{provider_id}"},
            )
            conn.execute(
                T(
                    "INSERT INTO llm_models (id, provider_id, model_identifier, display_name) "
                    "VALUES (:m, :p, 'm', 'M')"
                ),
                {"m": model_id, "p": provider_id},
            )
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO system_model_entries (setting, position, model_id) "
                    "VALUES ('prompt_improvement', 0, :m)"
                ),
                {"m": model_id},
            )

        command.upgrade(db.cfg, "0223")
        col = columns("audit_tool_calls")["prompt_improvement"]
        assert col["nullable"] is False and "false" in str(col["default"])
        with engine.begin() as conn:
            # A row written before the migration is an ordinary row.
            assert (
                conn.execute(
                    T("SELECT prompt_improvement FROM audit_tool_calls WHERE id = :i"),
                    {"i": event_id},
                ).scalar_one()
                is False
            )
            conn.execute(
                T(
                    "INSERT INTO system_model_entries (setting, position, model_id) "
                    "VALUES ('prompt_improvement', 0, :m)"
                ),
                {"m": model_id},
            )
        assert "prompt_improvement" in setting_check()

        command.downgrade(db.cfg, "0222")
        assert "prompt_improvement" not in columns("audit_tool_calls")
        assert "prompt_improvement" not in setting_check()
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T(
                        "SELECT count(*) FROM system_model_entries "
                        "WHERE setting = 'prompt_improvement'"
                    )
                ).scalar_one()
                == 0
            )
            assert (
                conn.execute(
                    T("SELECT count(*) FROM audit_tool_calls WHERE id = :i"), {"i": event_id}
                ).scalar_one()
                == 1
            )

        command.upgrade(db.cfg, "0223")
        assert "prompt_improvement" in columns("audit_tool_calls")
        assert "prompt_improvement" in setting_check()
    finally:
        engine.dispose()
