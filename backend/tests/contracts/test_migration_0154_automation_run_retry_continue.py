"""Migration 0154 — retry or continue a failed automation run.
Fresh schema on the assigned test database, a real up/down/up: the three new
``automation_runs`` columns are NULL on existing rows, a run may link to one
earlier run only, the state table cascades with its run, and the downgrade
removes all of it."""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _columns(engine, table: str) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}


def _tables(engine) -> set[str]:
    return set(sqlalchemy.inspect(engine).get_table_names())


def _insert_run(conn, instance_id, run_id, **links) -> None:
    cols = ["id", "instance_id", "trigger", "status", *links]
    values = [":id", ":i", "'manual'", "'error'", *(f":{k}" for k in links)]
    conn.execute(
        T(f"INSERT INTO automation_runs ({', '.join(cols)}) VALUES ({', '.join(values)})"),
        {"id": run_id, "i": instance_id, **links},
    )


def test_up_down_up_the_columns_the_link_check_and_the_state_table(migrated_db):
    db = migrated_db("0153")
    engine = sqlalchemy.create_engine(db.sync_url)
    user_id, automation_id, instance_id = (uuid.uuid4() for _ in range(3))
    first, second, third = (uuid.uuid4() for _ in range(3))
    try:
        assert "error_code" not in _columns(engine, "automation_runs")
        assert "automation_run_states" not in _tables(engine)
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:i, :e, 'u', :s, 'user')"
                ),
                {"i": user_id, "e": f"{user_id}@t.local", "s": str(user_id)},
            )
            conn.execute(
                T("INSERT INTO automations (id, display_name) VALUES (:a, 'x')"),
                {"a": automation_id},
            )
            conn.execute(
                T(
                    "INSERT INTO automation_instances (id, blueprint_id, user_id, status, enabled) "
                    "VALUES (:i, :a, :u, 'active', true)"
                ),
                {"i": instance_id, "a": automation_id, "u": user_id},
            )
            _insert_run(conn, instance_id, first)

        command.upgrade(db.cfg, "0154")
        assert {"error_code", "retry_of_run_id", "continue_of_run_id"} <= _columns(
            engine, "automation_runs"
        )
        assert "automation_run_states" in _tables(engine)
        with engine.begin() as conn:
            # NULL on the existing row.
            row = conn.execute(
                T(
                    "SELECT error_code, retry_of_run_id, continue_of_run_id "
                    "FROM automation_runs WHERE id = :i"
                ),
                {"i": first},
            ).one()
            assert tuple(row) == (None, None, None)
            _insert_run(conn, instance_id, second, retry_of_run_id=first)
            conn.execute(
                T(
                    "INSERT INTO automation_run_states (run_id, graph_fingerprint, wrote) "
                    "VALUES (:r, 'abc', true)"
                ),
                {"r": first},
            )
        # A run links to ONE earlier run, not both.
        try:
            with engine.begin() as conn:
                _insert_run(
                    conn, instance_id, third, retry_of_run_id=first, continue_of_run_id=second
                )
        except sqlalchemy.exc.IntegrityError:
            refused = True
        else:
            refused = False
        assert refused
        # The state dies with its run; a deleted source leaves the link NULL.
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM automation_runs WHERE id = :i"), {"i": first})
            assert conn.execute(T("SELECT count(*) FROM automation_run_states")).scalar_one() == 0
            assert (
                conn.execute(
                    T("SELECT retry_of_run_id FROM automation_runs WHERE id = :i"), {"i": second}
                ).scalar_one()
                is None
            )

        command.downgrade(db.cfg, "0153")
        assert "error_code" not in _columns(engine, "automation_runs")
        assert "retry_of_run_id" not in _columns(engine, "automation_runs")
        assert "automation_run_states" not in _tables(engine)

        command.upgrade(db.cfg, "head")
        assert "automation_run_states" in _tables(engine)
    finally:
        engine.dispose()
