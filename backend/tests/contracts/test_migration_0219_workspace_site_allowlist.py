"""Migration 0219 - a site allowlist for workspaces. The nullable ``network_allowlist`` column
(an existing workspace keeps NULL: the whole public web), its CHECK (a list of 1 to 64 entries,
only with internet access), the refusal table and a downgrade that refuses while a list is set."""

from __future__ import annotations

import pytest
import sqlalchemy
from alembic import command
from sqlalchemy.exc import IntegrityError

T = sqlalchemy.text


def _environment(conn, *, internet: bool = False) -> str:
    conn.execute(
        T(
            "INSERT INTO mcp_servers (id, display_name, kind, enabled) "
            "VALUES (gen_random_uuid(), 'Browser', 'environment', false)"
        )
    )
    server = conn.execute(T("SELECT id FROM mcp_servers LIMIT 1")).scalar_one()
    conn.execute(
        T("INSERT INTO execution_environments (id, internet_access) VALUES (:s, :i)"),
        {"s": server, "i": internet},
    )
    return server


def _set(conn, server, entries) -> None:
    conn.execute(
        T("UPDATE execution_environments SET network_allowlist = :a WHERE id = :s"),
        {"a": entries, "s": server},
    )


def test_an_existing_workspace_keeps_the_whole_public_web_and_the_table_comes_and_goes(
    migrated_db,
):
    db = migrated_db("0217")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            server = _environment(conn, internet=True)
        command.upgrade(db.cfg, "0219")
        with engine.connect() as conn:
            assert (
                conn.execute(
                    T("SELECT network_allowlist FROM execution_environments WHERE id = :s"),
                    {"s": server},
                ).scalar_one()
                is None
            )
        assert "environment_egress_refusals" in sqlalchemy.inspect(engine).get_table_names()
        command.downgrade(db.cfg, "0217")
        assert "environment_egress_refusals" not in sqlalchemy.inspect(engine).get_table_names()
        assert "network_allowlist" not in {
            c["name"] for c in sqlalchemy.inspect(engine).get_columns("execution_environments")
        }
        command.upgrade(db.cfg, "0219")
    finally:
        engine.dispose()


def test_the_check_wants_one_to_sixty_four_entries_and_internet_access(migrated_db):
    db = migrated_db("0219")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            on = _environment(conn, internet=True)
            _set(conn, on, ["a.example", "*.b.example"])
            _set(conn, on, [f"h{i}.example" for i in range(64)])
            _set(conn, on, None)
        for bad in ([], [f"h{i}.example" for i in range(65)], ["a.example", None]):
            with pytest.raises(IntegrityError), engine.begin() as conn:
                _set(conn, on, bad)
        with engine.begin() as conn:
            conn.execute(T("UPDATE execution_environments SET network_allowlist = NULL"))
        with pytest.raises(IntegrityError), engine.begin() as conn:
            # Internet access off, with a list.
            conn.execute(
                T(
                    "UPDATE execution_environments SET internet_access = false, "
                    "network_allowlist = ARRAY['a.example']"
                )
            )
    finally:
        engine.dispose()


def test_the_refusal_rows_cascade_with_the_workspace_and_are_one_per_host(migrated_db):
    db = migrated_db("0219")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            server = _environment(conn, internet=True)
            conn.execute(
                T(
                    "INSERT INTO environment_egress_refusals "
                    "(mcp_server_id, host, count, first_seen, last_seen) "
                    "VALUES (:s, 'cdn.example', 1, now(), now())"
                ),
                {"s": server},
            )
        for sql in (
            "INSERT INTO environment_egress_refusals (mcp_server_id, host, count, first_seen, "
            "last_seen) VALUES (:s, 'cdn.example', 1, now(), now())",
            "INSERT INTO environment_egress_refusals (mcp_server_id, host, count, first_seen, "
            "last_seen) VALUES (:s, 'x.example', 0, now(), now())",
            "INSERT INTO environment_egress_refusals (mcp_server_id, host, count, first_seen, "
            "last_seen) VALUES (:s, '', 1, now(), now())",
        ):
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(T(sql), {"s": server})
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM mcp_servers WHERE id = :s"), {"s": server})
            assert conn.execute(T("SELECT count(*) FROM environment_egress_refusals")).scalar() == 0
    finally:
        engine.dispose()


def test_the_downgrade_refuses_while_a_workspace_has_a_list(migrated_db):
    db = migrated_db("0219")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            server = _environment(conn, internet=True)
            _set(conn, server, ["a.example"])
        with pytest.raises(RuntimeError, match="site allowlist"):
            command.downgrade(db.cfg, "0217")
        with engine.begin() as conn:
            _set(conn, server, None)
        command.downgrade(db.cfg, "0217")
    finally:
        engine.dispose()
