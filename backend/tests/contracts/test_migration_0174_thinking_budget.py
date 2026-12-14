"""Migration 0174 - the per-model thinking budget.

Fresh schema, the assigned test database, a real up / down / up:
``llm_models.thinking_budget_tokens`` is NULL on every existing row, the CHECK
accepts NULL and any positive number and refuses 0 and negatives, the
downgrade drops the column and its constraint while the rows survive."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
CHECK = "ck_llm_models_thinking_budget_tokens"


def test_up_down_up_with_null_default_check_and_surviving_rows(migrated_db):
    db = migrated_db("0173")
    engine = sqlalchemy.create_engine(db.sync_url)
    provider_id, existing = uuid.uuid4(), uuid.uuid4()

    def model_insert(conn, value) -> None:
        conn.execute(
            T(
                "INSERT INTO llm_models (id, provider_id, model_identifier, display_name, "
                "thinking_budget_tokens) VALUES (:id, :p, :ident, 'M', :v)"
            ),
            {
                "id": str(uuid.uuid4()),
                "p": str(provider_id),
                "ident": f"m-{uuid.uuid4().hex[:8]}",
                "v": value,
            },
        )

    select_budget = T("SELECT thinking_budget_tokens FROM llm_models WHERE id = :id")
    try:
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO llm_providers (id, name, kind, base_url) "
                    "VALUES (:id, 'p', 'google', 'https://example.com')"
                ),
                {"id": str(provider_id)},
            )
            conn.execute(
                T(
                    "INSERT INTO llm_models (id, provider_id, model_identifier, display_name, "
                    "thinking_level) VALUES (:id, :p, 'existing', 'Existing', 'high')"
                ),
                {"id": str(existing), "p": str(provider_id)},
            )

        command.upgrade(db.cfg, "0174")
        with engine.begin() as conn:
            # An existing model changes nothing: no budget, its level untouched.
            assert conn.execute(select_budget, {"id": str(existing)}).scalar_one() is None
            for ok in (None, 1, 2048, 1_000_000):
                model_insert(conn, ok)
        for refused in (0, -1):
            with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
                model_insert(conn, refused)
        assert CHECK in {
            c["name"] for c in sqlalchemy.inspect(engine).get_check_constraints("llm_models")
        }

        command.downgrade(db.cfg, "0173")
        inspector = sqlalchemy.inspect(engine)
        assert "thinking_budget_tokens" not in {
            c["name"] for c in inspector.get_columns("llm_models")
        }
        assert CHECK not in {c["name"] for c in inspector.get_check_constraints("llm_models")}
        with engine.begin() as conn:
            row = conn.execute(
                T("SELECT thinking_level FROM llm_models WHERE id = :id"), {"id": str(existing)}
            ).scalar_one()
            assert row == "high"

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert conn.execute(select_budget, {"id": str(existing)}).scalar_one() is None
    finally:
        engine.dispose()
