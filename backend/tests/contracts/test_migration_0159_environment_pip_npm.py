"""Migration 0159 - pip and npm package lists in an environment's image.

Its own module (the 0143 test's reasoning). Fresh schema, the assigned test
database, a real up / down / up: the defaults, an existing row kept as it
was, the CHECKs on both lists (count cap, no NULL entry, the allowlist
pattern, a non-empty list only while its box is on), the build row's frozen
columns and ``installed``, and the downgrade dropping everything.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import sqlalchemy
from alembic import command

T = sqlalchemy.text
_NEW = ("python_enabled", "node_enabled", "pip_packages", "npm_packages", "allow_install_scripts")
_CHECKS = ("ck_execution_environments_pip_packages", "ck_execution_environments_npm_packages")


def _refused(engine, sql: str, **params) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params)
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _spec_cases() -> dict:
    path = Path(__file__).parents[1] / "fixtures" / "package_spec_cases.json"
    return json.loads(path.read_text())


def _columns(engine, table: str) -> dict[str, dict]:
    return {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns(table)}


def _checks(engine) -> set[str]:
    inspector = sqlalchemy.inspect(engine)
    return {c["name"] for c in inspector.get_check_constraints("execution_environments")}


def test_up_down_up_with_defaults_checks_and_build_columns(migrated_db):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "m0159",
        Path(__file__).parents[2] / "db/migrations/versions/0159_environment_pip_npm.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db = migrated_db("0158")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert not set(_NEW) & set(_columns(engine, "execution_environments"))
        existing = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO mcp_servers (id, display_name, kind) "
                    "VALUES (:i, 'Old', 'environment')"
                ),
                {"i": existing},
            )
            conn.execute(
                T("INSERT INTO execution_environments (id, packages) VALUES (:i, ARRAY['jq'])"),
                {"i": existing},
            )
            conn.execute(
                T(
                    "INSERT INTO environment_builds (id, environment_id, image_hash, base_image, "
                    "packages, status) VALUES (gen_random_uuid(), :i, :h, 'debian', "
                    "ARRAY['jq'], 'queued')"
                ),
                {"i": existing, "h": "a" * 64},
            )

        command.upgrade(db.cfg, "0159")
        for table in ("execution_environments", "environment_builds"):
            columns = _columns(engine, table)
            assert set(_NEW) <= set(columns)
            assert all(not columns[c]["nullable"] for c in _NEW)
        assert _columns(engine, "environment_builds")["installed"]["nullable"] is True
        assert set(_CHECKS) <= _checks(engine)

        with engine.begin() as conn:
            env = conn.execute(
                T("SELECT " + ", ".join(_NEW) + ", packages FROM execution_environments")
            ).one()
            build = conn.execute(
                T("SELECT " + ", ".join(_NEW) + ", installed FROM environment_builds")
            ).one()
        assert tuple(env) == (False, False, [], [], False, ["jq"])
        assert tuple(build) == (False, False, [], [], False, None)

        def update(column: str, value: str, *, python=None, node=None) -> bool:
            sets = [f"{column} = {value}"]
            if python is not None:
                sets.append(f"python_enabled = {python}")
            if node is not None:
                sets.append(f"node_enabled = {node}")
            return _refused(engine, "UPDATE execution_environments SET " + ", ".join(sets))

        # A list needs its box.
        assert update("pip_packages", "ARRAY['pandas']")
        assert not update("pip_packages", "ARRAY['pandas']", python="true")
        assert update("python_enabled", "false")  # the box off with the list in place
        assert not update("pip_packages", "'{}'::text[]", python="false")
        assert update("npm_packages", "ARRAY['lodash']", python="true")  # the wrong box
        assert not update("npm_packages", "ARRAY['lodash']", node="true")

        # The allowlist: good entries, then what must never get through.
        good = "ARRAY['pandas==2.2.3', 'requests>=2,<3', 'Foo_Bar.baz', 'x~=1.4', 'y==1.*']"
        assert not update("pip_packages", good, python="true")
        for bad in (
            "-r x",
            "--index-url=http://x",
            "pandas[extra]",
            "pandas;id",
            "a @ http://x",
            "git+https://x/y",
            "pandas==",
            "pa ndas",
            "pandas\n",
            " pandas",
            "",
            "pandas===1",
            "./x",
        ):
            assert _refused(
                engine,
                "UPDATE execution_environments SET python_enabled = true, "
                "pip_packages = ARRAY['pandas', :b]",
                b=bad,
            ), repr(bad)
        assert update("pip_packages", "ARRAY['pandas', NULL]", python="true")
        assert update(
            "pip_packages", "ARRAY(SELECT 'p' || g FROM generate_series(1, 201) g)", python="true"
        )
        assert not update(
            "pip_packages", "ARRAY(SELECT 'p' || g FROM generate_series(1, 200) g)", python="true"
        )

        good_npm = (
            "ARRAY['lodash', 'lodash2@4.17.21', '@types/node@^20', 'x@~1', 'y@>=1.2.0', 'z@latest']"
        )
        assert not update("npm_packages", good_npm, node="true")
        for bad in (
            "-g",
            "Lodash",
            "_x",
            ".x",
            "a@git+https://x/y",
            "a@file:../x",
            "a@https://x/y.tgz",
            "a@1 || 2",
            "a@>=1 <2",
            "user/repo",
            "@scope/",
            "a b",
        ):
            assert _refused(
                engine,
                "UPDATE execution_environments SET node_enabled = true, "
                "npm_packages = ARRAY['lodash', :b]",
                b=bad,
            ), repr(bad)
        assert update("npm_packages", "ARRAY['lodash', NULL]", node="true")

        # Parity with the code's allowlist: the very table the Python and the
        # vitest tests use, judged by Postgres with the migration's own pattern
        # (a read-only SELECT of the CHECK's regex test).
        cases = _spec_cases()
        for kind, pattern in (("pip", module._PIP), ("npm", module._NPM)):
            for verdict, expected in (("good", True), ("bad", False)):
                for spec in cases[kind][verdict]:
                    if "\x00" in spec:  # Postgres text cannot hold a NUL at all
                        continue
                    with engine.connect() as conn:
                        accepted = conn.execute(
                            T(
                                "SELECT array_to_string(ARRAY[:s], ' ') "
                                "~ ('^' || :p || '( ' || :p || ')*$')"
                            ),
                            {"s": spec, "p": pattern},
                        ).scalar()
                        # The CHECK's split-and-count guard (no element hides a space).
                        whole = conn.execute(
                            T(
                                "SELECT cardinality("
                                "string_to_array(array_to_string(ARRAY[:s], ' '), ' ')) "
                                "= 1"
                            ),
                            {"s": spec},
                        ).scalar()
                    # NPM names longer than 214 are the one rule only Python checks.
                    if kind == "npm" and len(spec) > 214:
                        continue
                    assert (accepted and whole) is expected, (kind, spec)

        # A build row freezes the same fields and stores what it installed.
        with engine.begin() as conn:
            conn.execute(
                T(
                    "UPDATE environment_builds SET python_enabled = true, "
                    "pip_packages = ARRAY['pandas'], allow_install_scripts = true, "
                    'installed = \'{"pip": [["pandas", "2.2.3"]], "npm": []}\'::jsonb'
                )
            )
            assert (
                conn.execute(T("SELECT installed->'pip'->0->>1 FROM environment_builds")).scalar()
                == "2.2.3"
            )

        command.downgrade(db.cfg, "0158")
        for table in ("execution_environments", "environment_builds"):
            assert not set(_NEW) & set(_columns(engine, table))
        assert "installed" not in _columns(engine, "environment_builds")
        assert not set(_CHECKS) & _checks(engine)
        with engine.begin() as conn:
            assert conn.execute(T("SELECT packages FROM execution_environments")).scalar() == ["jq"]

        command.upgrade(db.cfg, "0159")
        assert set(_NEW) <= set(_columns(engine, "execution_environments"))
        assert set(_CHECKS) <= _checks(engine)
    finally:
        engine.dispose()
