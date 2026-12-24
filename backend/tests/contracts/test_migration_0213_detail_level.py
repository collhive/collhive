"""Migration 0213 - the answer detail level. ``users.detail_level`` and ``groups.detail_level``
are nullable (NULL = not set, so every existing row keeps its prompts), each with a CHECK, and
``ck_audit_admin_actions_action_type`` gains the two audit types."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command
from sqlalchemy.exc import IntegrityError

T = sqlalchemy.text
AUDIT_TYPES = ("user_detail_level_changed", "group_detail_level_changed")


def _columns(engine, table: str) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}


def _audit_constraint(engine) -> str:
    with engine.connect() as conn:
        return conn.execute(
            T(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_audit_admin_actions_action_type'"
            )
        ).scalar_one()


def _level_of(engine, table: str, row_id) -> str | None:
    with engine.connect() as conn:
        return conn.execute(
            T(f"SELECT detail_level FROM {table} WHERE id = :i"), {"i": row_id}
        ).scalar_one()


def _new_user(engine, **columns) -> uuid.UUID:
    uid = uuid.uuid4()
    names = ", ".join(["id", "email", "display_name", "role", *columns])
    values = ", ".join([":i", ":e", ":n", "'user'", *(f":{c}" for c in columns)])
    with engine.begin() as conn:
        conn.execute(
            T(f"INSERT INTO users ({names}) VALUES ({values})"),
            {"i": uid, "e": f"{uid}@test.local", "n": "U", **columns},
        )
    return uid


def _new_group(engine, **columns) -> uuid.UUID:
    gid = uuid.uuid4()
    names = ", ".join(["id", "name", "profile_precedence", *columns])
    values = ", ".join([":i", ":n", ":p", *(f":{c}" for c in columns)])
    with engine.begin() as conn:
        conn.execute(
            T(f"INSERT INTO groups ({names}) VALUES ({values})"),
            {"i": gid, "n": f"g-{gid}", "p": uuid.uuid4().int % 10**9, **columns},
        )
    return gid


def test_up_down_up_adds_nullable_columns_and_the_audit_types(migrated_db):
    db = migrated_db("0212")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "detail_level" not in _columns(engine, "users")
        assert "detail_level" not in _columns(engine, "groups")
        before = _new_user(engine)
        group = _new_group(engine)

        command.upgrade(db.cfg, "0213")
        for table in ("users", "groups"):
            columns = {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns(table)}
            assert columns["detail_level"]["nullable"] is True
            assert columns["detail_level"]["default"] is None
        for name in AUDIT_TYPES:
            assert f"'{name}'" in _audit_constraint(engine)
        # Every existing row is unset.
        assert _level_of(engine, "users", before) is None
        assert _level_of(engine, "groups", group) is None

        command.downgrade(db.cfg, "0212")
        assert "detail_level" not in _columns(engine, "users")
        assert "detail_level" not in _columns(engine, "groups")
        for name in AUDIT_TYPES:
            assert name not in _audit_constraint(engine)
        assert "'service_daemons_restarted'" in _audit_constraint(engine)

        command.upgrade(db.cfg, "0213")
        assert "detail_level" in _columns(engine, "users")
    finally:
        engine.dispose()


def test_the_checks_accept_the_three_levels_and_null_and_nothing_else(migrated_db):
    db = migrated_db("0213")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        for level in ("plain", "balanced", "technical", None):
            _new_user(engine, detail_level=level)
            _new_group(engine, detail_level=level)
        for bad in ("", "Plain", "loud"):
            with pytest.raises(IntegrityError):
                _new_user(engine, detail_level=bad)
            with pytest.raises(IntegrityError):
                _new_group(engine, detail_level=bad)
    finally:
        engine.dispose()
