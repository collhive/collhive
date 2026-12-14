"""Migration 0161 - ``llm_models.output_retries``.

Fresh schema, the assigned test database, a real up / down / up: an existing
model takes the default (2, pydantic-ai's own), the CHECK accepts 0 and 5 and
refuses -1 and 6, the column is NOT NULL, and the downgrade drops the column
and its CHECK while the row survives.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
CHECK = "ck_llm_models_output_retries"


def test_up_down_up_with_default_check_and_surviving_row(migrated_db):
    db = migrated_db("0160")
    engine = sqlalchemy.create_engine(db.sync_url)
    provider_id, existing = uuid.uuid4(), uuid.uuid4()

    def columns() -> dict[str, dict]:
        return {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns("llm_models")}

    def checks() -> set[str]:
        inspector = sqlalchemy.inspect(engine)
        return {c["name"] for c in inspector.get_check_constraints("llm_models")}

    def insert(**overrides) -> None:
        cols = ["id", "provider_id", "model_identifier", "display_name", *overrides]
        params = {
            "id": str(uuid.uuid4()),
            "provider_id": str(provider_id),
            "model_identifier": f"m-{uuid.uuid4().hex[:8]}",
            "display_name": "M",
            **overrides,
        }
        with engine.begin() as conn:
            conn.execute(
                T(
                    f"INSERT INTO llm_models ({', '.join(cols)}) "
                    f"VALUES ({', '.join(':' + c for c in cols)})"
                ),
                params,
            )

    try:
        assert "output_retries" not in columns()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO llm_providers (id, name, kind, base_url) "
                    "VALUES (:id, 'p', 'openai_compatible', 'https://example.com')"
                ),
                {"id": str(provider_id)},
            )
            conn.execute(
                T(
                    "INSERT INTO llm_models (id, provider_id, model_identifier, display_name) "
                    "VALUES (:id, :p, 'existing', 'Existing')"
                ),
                {"id": str(existing), "p": str(provider_id)},
            )

        command.upgrade(db.cfg, "0161")
        assert columns()["output_retries"]["nullable"] is False
        assert CHECK in checks()
        select = T("SELECT output_retries FROM llm_models WHERE id = :id")
        with engine.begin() as conn:
            assert conn.execute(select, {"id": str(existing)}).scalar_one() == 2

        insert(output_retries=0)
        insert(output_retries=5)
        for refused in (-1, 6):
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                insert(output_retries=refused)
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            insert(output_retries=None)

        command.downgrade(db.cfg, "0160")
        assert "output_retries" not in columns()
        assert CHECK not in checks()
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT count(*) FROM llm_models WHERE id = :id"), {"id": str(existing)}
                ).scalar_one()
                == 1
            )

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert conn.execute(select, {"id": str(existing)}).scalar_one() == 2
    finally:
        engine.dispose()
