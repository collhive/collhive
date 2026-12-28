"""Migration 0216 - helper files. The four ``helper_files`` columns (default ``[]``, an existing
row reads it), the shape CHECK of the two live lists, and a downgrade that refuses while any table
holds helper files and otherwise removes everything."""

from __future__ import annotations

import importlib.util
import json
import uuid
from pathlib import Path

import pytest
import sqlalchemy
from alembic import command
from sqlalchemy.exc import IntegrityError

from backend.db.models.environments import HELPER_FILES_CHECK

T = sqlalchemy.text
TABLES = ("execution_environments", "environment_builds", "services", "service_revisions")
LIVE = {
    "execution_environments": "ck_execution_environments_helper_files",
    "services": "ck_services_helper_files",
}
LIST_ONLY = {
    "environment_builds": "ck_environment_builds_helper_files",
    "service_revisions": "ck_service_revisions_helper_files",
}


def _check(engine, name: str) -> str | None:
    with engine.connect() as conn:
        return conn.execute(
            T("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
            {"n": name},
        ).scalar_one_or_none()


def _columns(engine, table: str) -> dict[str, dict]:
    return {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns(table)}


def _environment(conn) -> str:
    conn.execute(
        T(
            "INSERT INTO mcp_servers (id, display_name, kind, enabled) "
            "VALUES (gen_random_uuid(), 'Scripts', 'environment', false)"
        )
    )
    server = conn.execute(T("SELECT id FROM mcp_servers LIMIT 1")).scalar_one()
    conn.execute(T("INSERT INTO execution_environments (id) VALUES (:s)"), {"s": server})
    return server


def _set(conn, server, files) -> None:
    conn.execute(
        T("UPDATE execution_environments SET helper_files = CAST(:f AS jsonb) WHERE id = :s"),
        {"f": json.dumps(files), "s": server},
    )


def _file(path="tools/run.sh", content="echo hi\n", executable=False) -> dict:
    return {"path": path, "content": content, "executable": executable}


def test_up_down_up_adds_the_columns_with_their_defaults_and_checks(migrated_db):
    db = migrated_db("0215")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        # A workspace that exists before the upgrade has no helper files after it.
        with engine.begin() as conn:
            server = _environment(conn)
        assert all("helper_files" not in _columns(engine, t) for t in TABLES)

        command.upgrade(db.cfg, "0216")
        for table in TABLES:
            column = _columns(engine, table)["helper_files"]
            assert column["nullable"] is False, table
            assert "[]" in str(column["default"]), table
        for name in (*LIVE.values(), *LIST_ONLY.values()):
            assert _check(engine, name), name
        with engine.connect() as conn:
            stored = conn.execute(
                T("SELECT helper_files FROM execution_environments WHERE id = :s"), {"s": server}
            ).scalar_one()
        assert stored == []

        command.downgrade(db.cfg, "0215")
        assert all("helper_files" not in _columns(engine, t) for t in TABLES)
        assert all(_check(engine, n) is None for n in (*LIVE.values(), *LIST_ONLY.values()))
        command.upgrade(db.cfg, "0216")
        assert "helper_files" in _columns(engine, "services")
    finally:
        engine.dispose()


def test_the_model_checks_are_the_migrations(migrated_db):
    path = (
        Path(__file__).resolve().parents[2]
        / "db"
        / "migrations"
        / "versions"
        / "0216_helper_files.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0216", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._CHECK == HELPER_FILES_CHECK
    db = migrated_db("0216")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        # Both live columns carry the very same constraint text.
        defs = {n: _check(engine, n).split("CHECK", 1)[1] for n in LIVE.values()}
        assert len(set(defs.values())) == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("files", "ok"),
    [
        ([], True),
        ([_file()], True),
        ([_file("a"), _file("b/c/d/e.txt", "é\n", True)], True),
        ([_file("x" * 200)], True),
        ([_file("x" * 201)], False),
        ([_file("a/b/c/d/e")], False),  # five segments
        ([_file("/abs")], False),
        ([_file(".hidden")], False),
        ([_file("a/../b")], False),
        ([_file("a//b")], False),
        ([_file("has space")], False),
        ([_file("a", executable="yes")], False),
        ([{"path": "a", "content": 1, "executable": False}], False),
        ([{"path": "a", "executable": False}], False),
        (["a"], False),
        ([_file(f"f{n}") for n in range(32)], True),
        ([_file(f"f{n}") for n in range(33)], False),
    ],
)
def test_the_check_bounds_the_shape_and_the_count(migrated_db, files, ok):
    db = migrated_db("0216")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            server = _environment(conn)
        if ok:
            with engine.begin() as conn:
                _set(conn, server, files)
        else:
            with pytest.raises(IntegrityError), engine.begin() as conn:
                _set(conn, server, files)
    finally:
        engine.dispose()


def test_a_downgrade_refuses_while_helper_files_exist(migrated_db):
    db = migrated_db("0216")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            server = _environment(conn)
            _set(conn, server, [_file()])
        with pytest.raises(RuntimeError, match="helper files"):
            command.downgrade(db.cfg, "0215")
        with engine.begin() as conn:
            _set(conn, server, [])
        command.downgrade(db.cfg, "0215")
        assert "helper_files" not in _columns(engine, "execution_environments")
    finally:
        engine.dispose()


def test_frozen_copies_never_block_a_downgrade(migrated_db):
    """A build's or a version's copy cannot be cleared by an admin: only a LIVE list blocks."""
    db = migrated_db("0216")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            server = _environment(conn)
            conn.execute(
                T(
                    "INSERT INTO environment_builds (id, environment_id, image_hash, base_image, "
                    "packages, status, helper_files) VALUES (gen_random_uuid(), :s, "
                    "repeat('a', 64), 'debian', '{}', 'queued', CAST(:f AS jsonb))"
                ),
                {"s": server, "f": json.dumps([_file()])},
            )
        command.downgrade(db.cfg, "0215")
        assert "helper_files" not in _columns(engine, "environment_builds")
    finally:
        engine.dispose()


def test_a_downgrade_refuses_while_a_published_version_has_helper_files(migrated_db):
    """The draft's helpers may be cleared while the published version's code still imports its
    own: downgrading would break every call of the service."""
    db = migrated_db("0216")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        sid, rid = uuid.uuid4(), uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 'Svc', 'service')"),
                {"i": sid},
            )
            conn.execute(
                T("INSERT INTO services (id, runtime, source) VALUES (:i, 'python', '')"),
                {"i": sid},
            )
            conn.execute(
                T(
                    "INSERT INTO service_revisions (id, service_id, number, source, source_hash,"
                    " image_hash, runtime, status, helper_files) VALUES (:r, :s, 1, '',"
                    " repeat('a', 64), repeat('b', 64), 'python', 'queued', CAST(:f AS jsonb))"
                ),
                {"r": rid, "s": sid, "f": json.dumps([_file("lib/x.py")])},
            )
            conn.execute(
                T(
                    "UPDATE services SET published_revision_id = :r, published_at = now() "
                    "WHERE id = :s"
                ),
                {"r": rid, "s": sid},
            )
        with pytest.raises(RuntimeError, match="published service version"):
            command.downgrade(db.cfg, "0215")
        # An unpublished revision's copy never blocks.
        with engine.begin() as conn:
            conn.execute(T("UPDATE services SET published_revision_id = NULL, published_at = NULL"))
        command.downgrade(db.cfg, "0215")
        assert "helper_files" not in _columns(engine, "service_revisions")
    finally:
        engine.dispose()
