"""Migration 0206 - ``service_revisions.hooks``, ``service_forget_jobs`` and the audit type."""

from __future__ import annotations

import sqlalchemy
from alembic import command


def _constraint(engine) -> str:
    with engine.connect() as conn:
        return conn.execute(
            sqlalchemy.text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_audit_admin_actions_action_type'"
            )
        ).scalar_one()


def test_up_down_up_creates_and_drops_the_hook_column_and_job_table(migrated_db):
    db = migrated_db("0205")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        inspector = sqlalchemy.inspect(engine)
        assert "service_forget_jobs" not in inspector.get_table_names()
        assert "hooks" not in {c["name"] for c in inspector.get_columns("service_revisions")}
        command.upgrade(db.cfg, "0206")
        assert "'service_user_data_forgotten'" in _constraint(engine)
        assert "'service_storage_deleted'" in _constraint(engine)
        inspector = sqlalchemy.inspect(engine)
        columns = {c["name"] for c in inspector.get_columns("service_forget_jobs")}
        assert columns == {
            "id",
            "service_id",
            "user_id",
            "created_at",
            "attempts",
            "next_attempt_at",
            "last_error",
        }
        # user_id is deliberately not a foreign key (the user's row is gone); service_id is.
        referred = {
            tuple(fk["constrained_columns"]): fk["referred_table"]
            for fk in inspector.get_foreign_keys("service_forget_jobs")
        }
        assert referred == {("service_id",): "services"}
        assert "hooks" in {c["name"] for c in inspector.get_columns("service_revisions")}
        command.downgrade(db.cfg, "0205")
        assert "service_user_data_forgotten" not in _constraint(engine)
        inspector = sqlalchemy.inspect(engine)
        assert "service_forget_jobs" not in inspector.get_table_names()
        assert "hooks" not in {c["name"] for c in inspector.get_columns("service_revisions")}
        command.upgrade(db.cfg, "0206")
        assert "service_forget_jobs" in sqlalchemy.inspect(engine).get_table_names()
    finally:
        engine.dispose()
