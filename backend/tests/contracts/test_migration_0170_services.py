"""Migration 0170 - services: the widened ``kind``,
``base_url`` and action-type CHECKs, the ``services`` sidecar and
``service_revisions``, and ``environment_builds`` re-pointed at
``mcp_servers`` (plus its ``service_runtime_version``).

Its own module (the 0149 test's reasoning). Fresh schema, the assigned test
database, a real up / down / up: the CHECK bounds and the pip-for-python /
npm-for-node rule, the CASCADEs, the one-open-revision index, the builds table
serving a service, and the downgrade refusing while a service exists and
restoring the old FK once none does.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
_SERVER = "INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, :n, :k)"
_HASH = "a" * 64
_OTHER_HASH = "b" * 64


def _refused(engine, sql: str, **params) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params)
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _tables(engine) -> set[str]:
    return set(sqlalchemy.inspect(engine).get_table_names())


def _fk_target(engine, table: str, column: str) -> str:
    for fk in sqlalchemy.inspect(engine).get_foreign_keys(table):
        if fk["constrained_columns"] == [column]:
            return fk["referred_table"]
    raise AssertionError(f"no FK on {table}.{column}")


def test_up_down_up_with_bounds_runtime_rules_cascades_and_the_builds_table(migrated_db):
    db = migrated_db("0169")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        user = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:i, 'u@x', 'U', 's', 'admin')"
                ),
                {"i": user},
            )
        assert "services" not in _tables(engine)
        assert (
            _fk_target(engine, "environment_builds", "environment_id") == "execution_environments"
        )
        assert _refused(engine, _SERVER, i=uuid.uuid4(), n="S", k="service")
        assert _refused(
            engine,
            "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
            "VALUES (gen_random_uuid(), :u, 'service_created', 'confirmed')",
            u=user,
        )

        command.upgrade(db.cfg, "0170")
        assert {"services", "service_revisions"} <= _tables(engine)
        assert _fk_target(engine, "environment_builds", "environment_id") == "mcp_servers"
        assert "service_runtime_version" in {
            c["name"] for c in sqlalchemy.inspect(engine).get_columns("environment_builds")
        }

        # A service server has no base_url; a native one still needs it.
        python, node = uuid.uuid4(), uuid.uuid4()
        assert not _refused(engine, _SERVER, i=python, n="Py", k="service")
        assert not _refused(engine, _SERVER, i=node, n="Js", k="service")
        assert _refused(engine, _SERVER, i=uuid.uuid4(), n="Nat", k="native_mcp")
        assert _refused(engine, _SERVER, i=uuid.uuid4(), n="Bad", k="nonsense")
        assert not _refused(
            engine,
            "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
            "VALUES (gen_random_uuid(), :u, 'service_build_requested', 'confirmed')",
            u=user,
        )

        insert = "INSERT INTO services (id, runtime) VALUES (:i, :r)"
        assert not _refused(engine, insert, i=python, r="python")
        assert not _refused(engine, insert, i=node, r="node")
        assert _refused(engine, insert, i=uuid.uuid4(), r="python")  # no mcp_servers row
        with engine.begin() as conn:
            row = conn.execute(
                T(
                    "SELECT source, base_image, packages, pip_packages, npm_packages, "
                    "allow_install_scripts, network_allowlist, call_timeout_seconds, "
                    "max_concurrent_calls FROM services WHERE id = :i"
                ),
                {"i": python},
            ).one()
        assert tuple(row) == ("", "debian:trixie-slim", [], [], [], False, [], 60, 8)

        update = "UPDATE services SET {} WHERE id = :i"
        for assignment in (
            "runtime = 'ruby'",
            f"source = repeat('x', {256 * 1024 + 1})",
            "base_image = '  '",
            "packages = ARRAY['Bad Name']",
            "packages = ARRAY['jq', NULL]",
            "pip_packages = ARRAY['pandas', '-e .']",
            "npm_packages = ARRAY['lodash']",  # npm for a python service
            "network_allowlist = ARRAY[NULL]::text[]",
            "network_allowlist = ARRAY(SELECT 'h' || g FROM generate_series(1, 65) g)",
            "call_timeout_seconds = 0",
            "call_timeout_seconds = 601",
            "max_concurrent_calls = 0",
            "max_concurrent_calls = 65",
        ):
            assert _refused(engine, update.format(assignment), i=python), assignment
        for assignment in (
            f"source = repeat('x', {256 * 1024})",
            "packages = ARRAY['jq', 'curl']",
            "pip_packages = ARRAY['pandas==2.2.3', 'requests']",
            "network_allowlist = ARRAY['api.example.com', '*.example.org:8443']",
            "call_timeout_seconds = 600",
            "max_concurrent_calls = 64",
        ):
            assert not _refused(engine, update.format(assignment), i=python), assignment
        # pip for a node service is refused; npm for it is fine.
        assert _refused(engine, update.format("pip_packages = ARRAY['pandas']"), i=node)
        assert not _refused(engine, update.format("npm_packages = ARRAY['lodash@4.17.21']"), i=node)

        # Revisions: statuses, hashes, finished pairing, one open per pair.
        rev = (
            "INSERT INTO service_revisions (id, service_id, source, source_hash, image_hash, "
            "runtime, status, finished_at) VALUES (gen_random_uuid(), :s, '', :h, :i, 'python', "
            ":st, {})"
        )
        args = {"s": python, "h": _HASH, "i": _OTHER_HASH}
        assert not _refused(engine, rev.format("NULL"), **args, st="queued")
        assert _refused(engine, rev.format("NULL"), **args, st="queued")  # one open per pair
        assert (
            _refused(engine, rev.format("NULL"), **{**args, "h": _OTHER_HASH}, st="running")
            is False
        )
        assert not _refused(engine, rev.format("now()"), **args, st="succeeded")  # finished: free
        assert not _refused(engine, rev.format("now()"), **args, st="failed")
        assert _refused(engine, rev.format("now()"), **args, st="queued")  # open needs no finish
        assert _refused(engine, rev.format("NULL"), **{**args, "h": "c" * 64}, st="succeeded")
        assert _refused(engine, rev.format("NULL"), **{**args, "h": "short"}, st="queued")
        assert _refused(engine, rev.format("NULL"), **args, st="nonsense")
        assert _refused(
            engine,
            "INSERT INTO service_revisions (id, service_id, source, source_hash, image_hash, "
            "runtime, tools) VALUES (gen_random_uuid(), :s, '', :h, :i, 'python', '{}'::jsonb)",
            **{**args, "h": "d" * 64},
        )  # tools must be an array
        assert _refused(
            engine,
            "INSERT INTO service_revisions (id, service_id, source, source_hash, image_hash, "
            "runtime) VALUES (gen_random_uuid(), :s, '', :h, :i, 'ruby')",
            **{**args, "h": "e" * 64},
        )

        # The builds table serves a service (its id IS the server's)...
        build = (
            "INSERT INTO environment_builds (id, environment_id, image_hash, base_image, packages, "
            "service_runtime_version) VALUES (gen_random_uuid(), :e, :h, 'debian:trixie-slim', "
            "'{}', :v)"
        )
        assert not _refused(engine, build, e=python, h=_HASH, v=1)
        assert _refused(engine, build, e=uuid.uuid4(), h=_HASH, v=None)  # no such server

        # ... and every row cascades from its server.
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM mcp_servers WHERE id = :i"), {"i": python})
            for table, column in (
                ("services", "id"),
                ("service_revisions", "service_id"),
                ("environment_builds", "environment_id"),
            ):
                assert (
                    conn.execute(
                        T(f"SELECT count(*) FROM {table} WHERE {column} = :i"), {"i": python}
                    ).scalar_one()
                    == 0
                ), table

        # Downgrade refuses while a service exists.
        with pytest.raises(RuntimeError, match="Refusing to downgrade 0170"):
            command.downgrade(db.cfg, "0169")
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM mcp_servers WHERE kind = 'service'"))
        command.downgrade(db.cfg, "0169")
        assert not ({"services", "service_revisions"} & _tables(engine))
        assert (
            _fk_target(engine, "environment_builds", "environment_id") == "execution_environments"
        )
        assert "service_runtime_version" not in {
            c["name"] for c in sqlalchemy.inspect(engine).get_columns("environment_builds")
        }
        assert _refused(engine, _SERVER, i=uuid.uuid4(), n="S2", k="service")
        # The append-only audit rows stay (the CHECK is restored NOT VALID); new
        # ones of the dropped types are refused.
        assert _refused(
            engine,
            "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
            "VALUES (gen_random_uuid(), :u, 'service_deleted', 'confirmed')",
            u=user,
        )

        command.upgrade(db.cfg, "0170")
        assert {"services", "service_revisions"} <= _tables(engine)
    finally:
        engine.dispose()
