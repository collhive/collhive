"""Migration 0210 - the ``service_daemons_restarted`` audit type."""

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


def test_up_down_up_adds_and_removes_the_audit_type_and_keeps_the_others(migrated_db):
    db = migrated_db("0209")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "service_daemons_restarted" not in _constraint(engine)
        command.upgrade(db.cfg, "0210")
        assert "'service_daemons_restarted'" in _constraint(engine)
        assert "'service_user_data_forgotten'" in _constraint(engine)
        command.downgrade(db.cfg, "0209")
        assert "service_daemons_restarted" not in _constraint(engine)
        assert "'service_user_data_forgotten'" in _constraint(engine)
        command.upgrade(db.cfg, "0210")
        assert "'service_daemons_restarted'" in _constraint(engine)
    finally:
        engine.dispose()
