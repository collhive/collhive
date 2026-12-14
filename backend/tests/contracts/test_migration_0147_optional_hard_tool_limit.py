"""Migration 0147 — the chat hard tool-call limit becomes optional and
automation steps get their own limit. Its own module (fresh
schema, the assigned test database, a real up/down/up).

- an EXISTING persona keeps its stored chat hard limit and soft limit, and its
  automation limit is a copy of its chat hard limit;
- a NEW persona has no chat hard limit (NULL) and an automation limit of 50;
- the CHECKs: hard / automation 1..100 or NULL; soft 1..100, below the hard
  limit only when one is set;
- ``tool_failure_retry_limit`` INT NOT NULL, CHECK 1..100, 10 for
  an existing AND a new persona; the downgrade drops it;
- the downgrade restores NOT NULL / default 10 / 1..50 (an off limit becomes
  10, one above 50 is clamped, a soft limit no longer below it is cleared),
  drops the automation column; a second upgrade restores the new shape.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _insert(conn, **cols) -> uuid.UUID:
    pid = uuid.uuid4()
    names = ["id", "name", *cols]
    values = [":id", ":n", *(f":{c}" for c in cols)]
    conn.execute(
        T(f"INSERT INTO personas ({', '.join(names)}) VALUES ({', '.join(values)})"),
        {"id": str(pid), "n": f"P-{pid.hex[:8]}", **cols},
    )
    return pid


def _limits(conn, pid) -> tuple:
    return conn.execute(
        T(
            "SELECT tool_call_hard_limit, tool_call_soft_limit, "
            "automation_tool_call_hard_limit FROM personas WHERE id = :i"
        ),
        {"i": str(pid)},
    ).one()


def _failure_limit(conn, pid) -> int:
    return conn.execute(
        T("SELECT tool_failure_retry_limit FROM personas WHERE id = :i"), {"i": str(pid)}
    ).scalar_one()


def _refused(engine, **cols) -> bool:
    try:
        with engine.begin() as conn:
            _insert(conn, **cols)
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def test_existing_values_are_kept_new_defaults_apply_and_the_round_trip_works(migrated_db):
    db = migrated_db("0146")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            plain = _insert(conn)  # hard = 10 (the 0129 default)
            custom = _insert(conn, tool_call_hard_limit=40, tool_call_soft_limit=12)

        command.upgrade(db.cfg, "0147")
        with engine.begin() as conn:
            # Existing personas: chat limits untouched, automation = a copy.
            assert _limits(conn, plain) == (10, None, 10)
            assert _limits(conn, custom) == (40, 12, 40)
            # A new persona: chat hard limit off, automation 50.
            fresh = _insert(conn)
            assert _limits(conn, fresh) == (None, None, 50)
            # Explicit off for both, and the widened range.
            off = _insert(conn, automation_tool_call_hard_limit=None)  # explicit NULL
            assert _limits(conn, off) == (None, None, None)
            assert _limits(conn, _insert(conn, tool_call_hard_limit=100))[0] == 100
            # A soft limit with the hard limit off may be 1..100.
            assert _limits(conn, _insert(conn, tool_call_soft_limit=100))[1] == 100
            # 10 for an existing persona and a new one alike.
            assert _failure_limit(conn, plain) == 10
            assert _failure_limit(conn, custom) == 10
            assert _failure_limit(conn, fresh) == 10
            assert _failure_limit(conn, _insert(conn, tool_failure_retry_limit=100)) == 100
            assert _failure_limit(conn, _insert(conn, tool_failure_retry_limit=1)) == 1

        # Refused: outside 1..100 (hard / automation), soft out of range, soft
        # not below a set hard limit.
        assert _refused(engine, tool_call_hard_limit=0)
        assert _refused(engine, tool_call_hard_limit=101)
        assert _refused(engine, automation_tool_call_hard_limit=0)
        assert _refused(engine, automation_tool_call_hard_limit=101)
        assert _refused(engine, tool_failure_retry_limit=0)
        assert _refused(engine, tool_failure_retry_limit=101)
        assert _refused(engine, tool_failure_retry_limit=None)  # NOT NULL
        assert _refused(engine, tool_call_soft_limit=0)
        assert _refused(engine, tool_call_soft_limit=101)
        assert _refused(engine, tool_call_hard_limit=10, tool_call_soft_limit=10)
        assert _refused(engine, tool_call_hard_limit=5, tool_call_soft_limit=8)
        assert not _refused(engine, tool_call_hard_limit=100, tool_call_soft_limit=99)

        # Downgrade: off -> 10, above 50 -> 50, a soft limit no longer below
        # the restored hard one is cleared; the automation column goes.
        with engine.begin() as conn:
            off_with_soft = _insert(conn, tool_call_soft_limit=30)  # hard NULL
            off_with_low_soft = _insert(conn, tool_call_soft_limit=4)
            big = _insert(conn, tool_call_hard_limit=90, tool_call_soft_limit=60)
        command.downgrade(db.cfg, "0146")
        columns = {c["name"] for c in sqlalchemy.inspect(engine).get_columns("personas")}
        assert "automation_tool_call_hard_limit" not in columns
        assert "tool_failure_retry_limit" not in columns
        with engine.begin() as conn:

            def old(pid):
                return conn.execute(
                    T(
                        "SELECT tool_call_hard_limit, tool_call_soft_limit "
                        "FROM personas WHERE id = :i"
                    ),
                    {"i": str(pid)},
                ).one()

            assert old(plain) == (10, None)
            assert old(custom) == (40, 12)
            assert old(fresh) == (10, None)
            assert old(off_with_soft) == (10, None)
            assert old(off_with_low_soft) == (10, 4)
            assert old(big) == (50, None)
        # The restored CHECKs and NOT NULL.
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            _insert(conn, tool_call_hard_limit=51)
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(T("UPDATE personas SET tool_call_hard_limit = NULL"))

        # Up again: stored values stay, the shape is the new one.
        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert _limits(conn, custom) == (40, 12, 40)
            assert _limits(conn, _insert(conn)) == (None, None, 50)
            assert _failure_limit(conn, custom) == 10
    finally:
        engine.dispose()
