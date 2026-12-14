"""Migration 0202 - the build-time files' reserved path is /opt/collhive. A real up / down / up:
the CHECK refuses a file under /opt/collhive, the downgrade restores 0189's identical rule,
an older database's different check is replaced on upgrade, and the model's CHECK text is
the migration's."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy
from alembic import command

from backend.tests.contracts.test_migration_0189_environment_build_files import (
    _environment,
    _set_files,
    entry,
)


def _migration():
    spec = importlib.util.spec_from_file_location(
        "m0202",
        Path(__file__).parents[2]
        / "db/migrations/versions/0202_environment_files_reserved_path.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_reserved_path_is_refused_after_upgrade(migrated_db):
    db = migrated_db("0202")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        env = _environment(engine, "E")
        assert _set_files(engine, env, [entry(path="/opt/collhive")]) is True
        assert _set_files(engine, env, [entry(path="/opt/collhive/python")]) is True
        assert _set_files(engine, env, [entry(path="/opt/collhive/x")]) is True
        assert _set_files(engine, env, [entry(path="/opt/collhivex")]) is False
    finally:
        engine.dispose()


def test_down_up_keeps_the_reserved_path(migrated_db):
    db = migrated_db("0202")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        env = _environment(engine, "E")
        command.downgrade(db.cfg, "0201")
        assert _set_files(engine, env, [entry(path="/opt/collhive/x")]) is True
        command.upgrade(db.cfg, "0202")
        assert _set_files(engine, env, [entry(path="/opt/collhive/x")]) is True
        assert _set_files(engine, env, [entry(path="/opt/collhivex")]) is False
    finally:
        engine.dispose()


def test_upgrade_replaces_whatever_check_a_database_carries(migrated_db):
    """A database created before the rename carries 0189's check with another reserved path."""
    m0202 = _migration()
    db = migrated_db("0201")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        env = _environment(engine, "E")
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "ALTER TABLE execution_environments "
                    "DROP CONSTRAINT ck_execution_environments_files"
                )
            )
            conn.execute(
                sqlalchemy.text(
                    "ALTER TABLE execution_environments ADD CONSTRAINT "
                    f"ck_execution_environments_files CHECK ({m0202._check('/opt/legacy')})"
                )
            )
        assert _set_files(engine, env, [entry(path="/opt/legacy/x")]) is True
        assert _set_files(engine, env, [entry(path="/opt/collhive/x")]) is False
        _set_files(engine, env, [])
        command.upgrade(db.cfg, "0202")
        assert _set_files(engine, env, [entry(path="/opt/collhive/x")]) is True
        assert _set_files(engine, env, [entry(path="/opt/legacy/x")]) is False
    finally:
        engine.dispose()


def test_the_models_check_is_the_migrations_check():
    from backend.db.models.environments import ExecutionEnvironment

    constraints = {
        c.name: str(c.sqltext)
        for c in ExecutionEnvironment.__table__.constraints
        if getattr(c, "sqltext", None) is not None
    }
    assert constraints["ck_execution_environments_files"] == _migration()._check("/opt/collhive")
