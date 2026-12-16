"""Migration 0210 - build-time files for services. ``services.files`` (the draft's) and
``service_revisions.files`` (frozen on a revision), both JSONB NOT NULL default ``[]``: every
existing service and revision keeps none. The shape CHECK of ``services.files`` is the
environments'. The downgrade refuses while either holds files."""

from __future__ import annotations

import json
import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text

_FILE = {
    "url": "https://example.com/a.tar.gz",
    "sha256": "a" * 64,
    "path": "/opt/a",
    "unpack": True,
}


def _columns(engine, table: str = "services") -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}


def _new_service(engine, name: str, **columns) -> uuid.UUID:
    sid = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, :n, 'service')"),
            {"i": sid, "n": name},
        )
        names = ", ".join(["id", "runtime", "source", *columns])
        values = ", ".join([":i", "'python'", "''", *(f"CAST(:{c} AS jsonb)" for c in columns)])
        conn.execute(T(f"INSERT INTO services ({names}) VALUES ({values})"), {"i": sid, **columns})
    return sid


def _new_revision(engine, service_id, files: str | None = None) -> None:
    columns, values = ("", "") if files is None else (", files", ", CAST(:f AS jsonb)")
    with engine.begin() as conn:
        conn.execute(
            T(
                "INSERT INTO service_revisions (id, service_id, number, source, source_hash,"
                f" image_hash, runtime, status{columns}) VALUES (:r, :s, 1, '',"
                f" repeat('a', 64), repeat('b', 64), 'python', 'queued'{values})"
            ),
            {"r": uuid.uuid4(), "s": service_id, **({} if files is None else {"f": files})},
        )


def test_up_down_up_gives_existing_services_and_revisions_no_files(migrated_db):
    db = migrated_db("0209")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "files" not in _columns(engine)
        existing = _new_service(engine, "Before")
        _new_revision(engine, existing)

        command.upgrade(db.cfg, "0210")
        assert "files" in _columns(engine) and "files" in _columns(engine, "service_revisions")
        with engine.begin() as conn:
            assert conn.execute(T("SELECT files FROM services")).scalar_one() == []
            assert conn.execute(T("SELECT files FROM service_revisions")).scalar_one() == []

        command.downgrade(db.cfg, "0209")
        assert "files" not in _columns(engine)
        assert "files" not in _columns(engine, "service_revisions")
        command.upgrade(db.cfg, "0210")
        assert "files" in _columns(engine)
    finally:
        engine.dispose()


def test_the_services_check_is_the_environments_shape_check(migrated_db):
    db = migrated_db("0210")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        _new_service(engine, "Good", files=json.dumps([_FILE]))
        for bad in (
            [{**_FILE, "url": "http://example.com/a.tar.gz"}],
            [{**_FILE, "sha256": "short"}],
            [{**_FILE, "path": "/etc/x"}],
            [{**_FILE, "path": "/opt/collhive/x"}],
            [{**_FILE, "unpack": "yes"}],
            [{**_FILE, "strip_components": 4}],
            [{**_FILE, "path": f"/opt/f{i}"} for i in range(33)],
        ):
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                _new_service(engine, "Bad", files=json.dumps(bad))
    finally:
        engine.dispose()


def test_downgrade_refuses_while_a_service_has_files(migrated_db):
    db = migrated_db("0210")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        _new_service(engine, "Has files", files=json.dumps([_FILE]))
        with pytest.raises(RuntimeError, match="build-time files"):
            command.downgrade(db.cfg, "0209")
        with engine.begin() as conn:
            conn.execute(T("UPDATE services SET files = '[]'"))
        command.downgrade(db.cfg, "0209")
        assert "files" not in _columns(engine)
    finally:
        engine.dispose()


def test_downgrade_refuses_while_a_revision_has_files(migrated_db):
    db = migrated_db("0210")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        sid = _new_service(engine, "Revision files")
        _new_revision(engine, sid, json.dumps([_FILE]))
        with pytest.raises(RuntimeError, match="build-time files"):
            command.downgrade(db.cfg, "0209")
        with engine.begin() as conn:
            conn.execute(T("UPDATE service_revisions SET files = '[]'"))
        command.downgrade(db.cfg, "0209")
        assert "files" not in _columns(engine, "service_revisions")
    finally:
        engine.dispose()
