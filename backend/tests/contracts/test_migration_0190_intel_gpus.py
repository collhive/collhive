"""Migration 0190 - Intel GPUs. A real up / down / up on a fresh schema: the
environment's ``gpu`` value check gains ``intel``, every existing row keeps its value, and the
downgrade refuses while an environment asks for ``intel``."""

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


def _gpu_of(engine, env) -> str:
    with engine.begin() as conn:
        return conn.execute(
            T("SELECT gpu FROM execution_environments WHERE id = :i"), {"i": env}
        ).scalar_one()


def _set(engine, env, value: str) -> bool:
    return not _refused(
        engine, "UPDATE execution_environments SET gpu = :v WHERE id = :i", {"v": value, "i": env}
    )


def test_up_down_up_adds_intel_and_keeps_every_existing_value(migrated_db):
    db = migrated_db("0189")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        plain = _environment(engine, "Plain")
        asks = _environment(engine, "Asks")
        assert _set(engine, asks, "amd")
        assert not _set(engine, plain, "intel")  # 0189's check does not know it

        command.upgrade(db.cfg, "0190")
        assert (_gpu_of(engine, plain), _gpu_of(engine, asks)) == ("none", "amd")
        for value, accepted in (
            ("none", True),
            ("any", True),
            ("nvidia", True),
            ("amd", True),
            ("intel", True),
            ("INTEL", False),
            ("", False),
            ("matrox", False),
        ):
            assert _set(engine, plain, value) is accepted, value
        assert _set(engine, plain, "none")

        command.downgrade(db.cfg, "0189")
        assert (_gpu_of(engine, plain), _gpu_of(engine, asks)) == ("none", "amd")
        assert not _set(engine, plain, "intel")
        command.upgrade(db.cfg, "0190")
        assert _set(engine, plain, "intel")
    finally:
        engine.dispose()


def test_downgrade_refuses_while_an_environment_asks_for_intel_and_keeps_the_check(migrated_db):
    db = migrated_db("0190")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        env = _environment(engine, "Render")
        assert _set(engine, env, "intel")
        with pytest.raises(RuntimeError, match="0190"):
            command.downgrade(db.cfg, "0189")
        # Refused before any change: the row and the wider check are as they were.
        assert _gpu_of(engine, env) == "intel"
        assert _set(engine, env, "intel")
        assert _set(engine, env, "any")
        command.downgrade(db.cfg, "0189")
        assert not _set(engine, env, "intel")
    finally:
        engine.dispose()


def test_downgrade_refuses_while_a_runners_stored_report_lists_an_intel_gpu(migrated_db):
    db = migrated_db("0190")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        runner = _runner(engine, "Intel box")
        report = (
            '[{"id": "nvidia:GPU-1", "vendor": "nvidia"}, '
            '{"id": "intel:renderD128", "vendor": "intel", "memory_mib": null}]'
        )
        with engine.begin() as conn:
            conn.execute(
                T("UPDATE sandbox_runners SET gpus = CAST(:g AS jsonb) WHERE id = :i"),
                {"g": report, "i": runner},
            )
        with pytest.raises(RuntimeError, match="0190") as raised:
            command.downgrade(db.cfg, "0189")
        message = str(raised.value)
        assert "remove the `intel:` entry" in message and "Check now" in message
        # Refused before any change.
        assert _set(engine, _environment(engine, "E"), "intel")
        with engine.begin() as conn:
            conn.execute(T("UPDATE execution_environments SET gpu = 'none'"))
            conn.execute(
                T("UPDATE sandbox_runners SET gpus = '[]'::jsonb"),
            )
        command.downgrade(db.cfg, "0189")
    finally:
        engine.dispose()


def test_downgrade_succeeds_with_a_non_intel_report_and_no_intel_environment(migrated_db):
    db = migrated_db("0190")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        runner = _runner(engine, "GPU box")
        report = (
            '[{"id": "nvidia:GPU-1", "vendor": "nvidia", "memory_mib": 24576}, '
            '{"id": "amd:renderD129", "vendor": "amd", "memory_mib": 65536}]'
        )
        with engine.begin() as conn:
            conn.execute(
                T("UPDATE sandbox_runners SET gpus = CAST(:g AS jsonb) WHERE id = :i"),
                {"g": report, "i": runner},
            )
        env = _environment(engine, "Render")
        assert _set(engine, env, "any")
        command.downgrade(db.cfg, "0189")
        assert not _set(engine, env, "intel")
        with engine.begin() as conn:
            kept = conn.execute(
                T("SELECT jsonb_array_length(gpus) FROM sandbox_runners WHERE id = :i"),
                {"i": runner},
            ).scalar_one()
        assert kept == 2
    finally:
        engine.dispose()
