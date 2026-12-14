"""Migration 0189 - pinned build-time files for environments. A real up / down /
up on a fresh schema: the ``files`` columns with their ``[]`` default, an existing row left as it
was, the CHECK on an environment's list (count, the shape of each entry, the https / hex /
allowed-root / reserved-path rules), the build's frozen copy, the downgrade refusal, and the
model's CHECK text matching the migration's."""

from __future__ import annotations

import importlib.util
import json
import uuid
from pathlib import Path

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
SHA = "a" * 64


def _columns(engine, table: str) -> dict[str, dict]:
    return {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns(table)}


def _environment(engine, name: str) -> uuid.UUID:
    eid = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, :n, 'environment')"),
            {"i": eid, "n": name},
        )
        conn.execute(T("INSERT INTO execution_environments (id) VALUES (:i)"), {"i": eid})
    return eid


def _set_files(engine, env, files) -> bool:
    """True when the database REFUSED the list."""
    try:
        with engine.begin() as conn:
            conn.execute(
                T("UPDATE execution_environments SET files = CAST(:f AS jsonb) WHERE id = :i"),
                {"f": json.dumps(files), "i": env},
            )
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def entry(**over):
    return {
        "url": "https://example.com/blender.tar.xz",
        "sha256": SHA,
        "path": "/opt/blender",
        "unpack": True,
        **over,
    }


def test_up_down_up_adds_the_columns_and_changes_nothing_for_existing_rows(migrated_db):
    db = migrated_db("0188")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        env = _environment(engine, "Before")
        assert "files" not in _columns(engine, "execution_environments")

        command.upgrade(db.cfg, "0189")
        for table in ("execution_environments", "environment_builds"):
            column = _columns(engine, table)["files"]
            assert column["nullable"] is False
            assert "'[]'::jsonb" in str(column["default"])
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT files FROM execution_environments WHERE id = :i"), {"i": env}
                ).scalar_one()
                == []
            )

        command.downgrade(db.cfg, "0188")
        assert "files" not in _columns(engine, "execution_environments")
        assert "files" not in _columns(engine, "environment_builds")
        command.upgrade(db.cfg, "0189")
        assert "files" in _columns(engine, "execution_environments")
    finally:
        engine.dispose()


def test_the_check_accepts_good_lists_and_refuses_bad_shapes(migrated_db):
    db = migrated_db("0189")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        env = _environment(engine, "E")
        good = [
            [],
            [entry()],
            [entry(), entry(path="/usr/local/share/fonts/x.ttf", unpack=False)],
            [entry(path="/opt/collhivex"), entry(path="/opt/collhive-x/y")],
            [entry(url="https://example.com:8443/a?b=c")],
            [entry(strip_components=0), entry(path="/opt/y", strip_components=3)],
            [{k: v for k, v in entry().items() if k != "strip_components"}],  # absent is 0
        ]
        for files in good:
            assert _set_files(engine, env, files) is False, files

        bad = {
            "not a list": {"a": 1},
            "an element that is not an object": ["x"],
            "no url": [{k: v for k, v in entry().items() if k != "url"}],
            "no sha256": [{k: v for k, v in entry().items() if k != "sha256"}],
            "no path": [{k: v for k, v in entry().items() if k != "path"}],
            "no unpack": [{k: v for k, v in entry().items() if k != "unpack"}],
            "unpack as a string": [entry(unpack="yes")],
            "strip below 0": [entry(strip_components=-1)],
            "strip above 3": [entry(strip_components=4)],
            "strip as a string": [entry(strip_components="1")],
            "strip as a fraction": [entry(strip_components=1.5)],
            "http": [entry(url="http://example.com/a")],
            "ftp": [entry(url="ftp://example.com/a")],
            "a space in the url": [entry(url="https://example.com/a b")],
            "url as a number": [entry(url=5)],
            "short sha": [entry(sha256="a" * 63)],
            "long sha": [entry(sha256="a" * 65)],
            "upper-case sha": [entry(sha256="A" * 64)],
            "non-hex sha": [entry(sha256="g" * 64)],
            "relative path": [entry(path="opt/x")],
            "outside the roots": [entry(path="/etc/x")],
            "the root itself": [entry(path="/opt/")],
            "a dot-dot component": [entry(path="/opt/a/../b")],
            "a trailing dot-dot": [entry(path="/opt/a/..")],
            "a dot component": [entry(path="/opt/./a")],
            "a double slash": [entry(path="/opt//a")],
            "a trailing slash": [entry(path="/opt/a/")],
            "reserved": [entry(path="/opt/collhive")],
            "under reserved": [entry(path="/opt/collhive/python")],
            "a space": [entry(path="/opt/a b")],
            "a quote": [entry(path='/opt/a"b')],
            "a semicolon": [entry(path="/opt/a;b")],
            "33 files": [entry(path=f"/opt/f{i}") for i in range(33)],
            "null": None,
        }
        for label, files in bad.items():
            assert _set_files(engine, env, files) is True, label
        # 32 is the most
        assert _set_files(engine, env, [entry(path=f"/opt/f{i}") for i in range(32)]) is False
        # a NULL column is refused by NOT NULL too
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    T("UPDATE execution_environments SET files = NULL WHERE id = :i"), {"i": env}
                )
    finally:
        engine.dispose()


def test_a_build_freezes_a_list_and_nothing_else(migrated_db):
    db = migrated_db("0189")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        env = _environment(engine, "E")
        insert = (
            "INSERT INTO environment_builds (id, environment_id, image_hash, base_image, "
            "packages, files) VALUES (:id, :env, :h, 'debian:trixie-slim', '{}', "
            "CAST(:f AS jsonb)) "
        )

        def add(files) -> bool:
            try:
                with engine.begin() as conn:
                    conn.execute(
                        T(insert),
                        {
                            "id": uuid.uuid4(),
                            "env": env,
                            "h": uuid.uuid4().hex * 2,
                            "f": json.dumps(files),
                        },
                    )
            except sqlalchemy.exc.IntegrityError:
                return True
            return False

        assert add([entry()]) is False
        assert add([]) is False
        assert add({"a": 1}) is True
        # the default of a build that names no files
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO environment_builds (id, environment_id, image_hash, base_image, "
                    "packages) VALUES (:id, :env, :h, 'debian:trixie-slim', '{}')"
                ),
                {"id": uuid.uuid4(), "env": env, "h": "c" * 64},
            )
            assert (
                conn.execute(
                    T("SELECT files FROM environment_builds WHERE image_hash = :h"), {"h": "c" * 64}
                ).scalar_one()
                == []
            )
    finally:
        engine.dispose()


def test_downgrade_refuses_while_an_environment_has_files(migrated_db):
    db = migrated_db("0189")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        env = _environment(engine, "E")
        assert _set_files(engine, env, [entry()]) is False
        with pytest.raises(Exception, match="pinned build-time files"):
            command.downgrade(db.cfg, "0188")
        assert "files" in _columns(engine, "execution_environments")
        assert _set_files(engine, env, []) is False
        command.downgrade(db.cfg, "0188")
        assert "files" not in _columns(engine, "execution_environments")
    finally:
        engine.dispose()


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).parents[2] / "db/migrations/versions" / filename
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_0202_restores_this_check_on_downgrade():
    """0202 downgrade must rebuild exactly this check.
    The model now matches 0202 (test_migration_0202_environment_files_reserved_path)."""
    m0189 = _load("m0189", "0189_environment_build_files.py")
    m0202 = _load("m0202", "0202_environment_files_reserved_path.py")
    assert m0202._check("/opt/collhive") == m0189._FILES_CHECK


def test_the_check_cap_is_the_constant():
    from backend.constants import ENVIRONMENT_MAX_FILES

    assert ENVIRONMENT_MAX_FILES == 32  # migration 0189 freezes the literal 32


def test_the_check_accepts_underscores_in_a_path(migrated_db):
    db = migrated_db("0189")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        env = _environment(engine, "E")
        path = "/opt/blender/5.2/extensions/system/extra_curve_objectes"
        assert _set_files(engine, env, [entry(path=path)]) is False
    finally:
        engine.dispose()


def test_downgrade_also_refuses_while_a_build_holds_files(migrated_db):
    db = migrated_db("0189")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        env = _environment(engine, "E")
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO environment_builds (id, environment_id, image_hash, base_image, "
                    "packages, files) VALUES (:id, :env, :h, 'debian:trixie-slim', '{}', "
                    "CAST(:f AS jsonb))"
                ),
                {"id": uuid.uuid4(), "env": env, "h": "d" * 64, "f": json.dumps([entry()])},
            )
        assert _set_files(engine, env, []) is False  # the environment itself has none
        with pytest.raises(Exception, match="environment or a build has pinned build-time"):
            command.downgrade(db.cfg, "0188")
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM environment_builds"))
        command.downgrade(db.cfg, "0188")
        assert "files" not in _columns(engine, "environment_builds")
    finally:
        engine.dispose()
