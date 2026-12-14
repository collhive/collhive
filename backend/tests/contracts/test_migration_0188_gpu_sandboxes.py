"""Migration 0188 - GPU sandboxes. A real up / down / up on a fresh schema: the
dedicated flag and the GPU report on a runner, the environment's ``gpu`` with its value check, the
session's ``gpu_id``, every existing row keeping today's behaviour, and the downgrade refusals."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _columns(engine, table: str) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}


def _refused(engine, sql: str, params: dict | None = None) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params or {})
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _runner(engine, name: str) -> uuid.UUID:
    rid = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T(
                "INSERT INTO sandbox_runners (id, display_name, base_url, is_default) "
                "VALUES (:i, :n, 'http://r:8100', false)"
            ),
            {"i": rid, "n": name},
        )
    return rid


def _environment(engine, name: str) -> uuid.UUID:
    eid = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, :n, 'environment')"),
            {"i": eid, "n": name},
        )
        conn.execute(T("INSERT INTO execution_environments (id) VALUES (:i)"), {"i": eid})
    return eid


def test_up_down_up_adds_the_columns_and_changes_nothing_for_existing_rows(migrated_db):
    db = migrated_db("0187")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        runner = _runner(engine, "Before")
        env = _environment(engine, "Env before")
        assert "dedicated" not in _columns(engine, "sandbox_runners")

        command.upgrade(db.cfg, "0188")
        assert {"dedicated", "gpus"} <= _columns(engine, "sandbox_runners")
        assert "gpu" in _columns(engine, "execution_environments")
        assert "gpu_id" in _columns(engine, "environment_sessions")
        with engine.begin() as conn:
            row = conn.execute(
                T("SELECT dedicated, gpus FROM sandbox_runners WHERE id = :i"), {"i": runner}
            ).one()
            gpu = conn.execute(
                T("SELECT gpu FROM execution_environments WHERE id = :i"), {"i": env}
            ).scalar_one()
        assert tuple(row) == (False, [])
        assert gpu == "none"

        command.downgrade(db.cfg, "0187")
        assert not {"dedicated", "gpus"} & _columns(engine, "sandbox_runners")
        assert "gpu" not in _columns(engine, "execution_environments")
        assert "gpu_id" not in _columns(engine, "environment_sessions")
        command.upgrade(db.cfg, "0188")
        assert {"dedicated", "gpus"} <= _columns(engine, "sandbox_runners")
    finally:
        engine.dispose()


def test_the_gpu_values_and_the_report_shape_are_checked(migrated_db):
    db = migrated_db("0188")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        env = _environment(engine, "E")
        for value, refused in (
            ("none", False),
            ("any", False),
            ("nvidia", False),
            ("amd", False),
            ("intel", True),
            ("", True),
            ("NVIDIA", True),
        ):
            assert (
                _refused(
                    engine,
                    "UPDATE execution_environments SET gpu = :v WHERE id = :i",
                    {"v": value, "i": env},
                )
                is refused
            ), value
        runner = _runner(engine, "R")
        assert _refused(
            engine, "UPDATE sandbox_runners SET gpus = '{}'::jsonb WHERE id = :i", {"i": runner}
        )
        assert not _refused(
            engine,
            "UPDATE sandbox_runners SET dedicated = true, "
            'gpus = \'[{"id": "nvidia:0"}]\'::jsonb WHERE id = :i',
            {"i": runner},
        )
    finally:
        engine.dispose()


def test_downgrade_refuses_while_a_gpu_is_asked_for_or_a_runner_is_dedicated(migrated_db):
    db = migrated_db("0188")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        env = _environment(engine, "Render")
        runner = _runner(engine, "GPU box")
        with engine.begin() as conn:
            conn.execute(
                T("UPDATE execution_environments SET gpu = 'any' WHERE id = :i"), {"i": env}
            )
        with pytest.raises(RuntimeError, match="0188"):
            command.downgrade(db.cfg, "0187")
        with engine.begin() as conn:
            conn.execute(
                T("UPDATE execution_environments SET gpu = 'none' WHERE id = :i"), {"i": env}
            )
            conn.execute(
                T("UPDATE sandbox_runners SET dedicated = true WHERE id = :i"), {"i": runner}
            )
        with pytest.raises(RuntimeError, match="0188"):
            command.downgrade(db.cfg, "0187")
        with engine.begin() as conn:
            conn.execute(
                T("UPDATE sandbox_runners SET dedicated = false WHERE id = :i"), {"i": runner}
            )
        command.downgrade(db.cfg, "0187")
        assert "gpu" not in _columns(engine, "execution_environments")
    finally:
        engine.dispose()
