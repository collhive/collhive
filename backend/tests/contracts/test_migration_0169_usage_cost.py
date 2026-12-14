"""Migration 0169 - usage per answer: ``users.usage_visibility``
(a CHECK against ``UsageVisibility``) and the cost snapshot columns on
``audit_tool_calls`` (NUMERIC cost, never float), plus the new admin action
type. A real up/down/up on data that exists before the migration."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command
from sqlalchemy.dialects import postgresql

from backend.db.constants import (
    AdminActionType,
)
from backend.db.models.governance import AuditEvent

T = sqlalchemy.text


def _insert_user(conn, usage_visibility: str | None = None) -> uuid.UUID:
    uid = uuid.uuid4()
    cols = "id, email, display_name, role, auth_source, active"
    vals = ":id, :email, 'U', 'user', 'local', true"
    params: dict = {"id": str(uid), "email": f"{uid}@t.local"}
    if usage_visibility is not None:
        cols += ", usage_visibility"
        vals += ", :v"
        params["v"] = usage_visibility
    conn.execute(T(f"INSERT INTO users ({cols}) VALUES ({vals})"), params)
    return uid


def _insert_audit(conn, user_id: uuid.UUID, **extra) -> uuid.UUID:
    aid = uuid.uuid4()
    cols = ["id", "user_id", "user_role", "status"] + list(extra)
    marks = [":id", ":u", "'user'", "'success'"] + [f":{k}" for k in extra]
    conn.execute(
        T(f"INSERT INTO audit_tool_calls ({', '.join(cols)}) VALUES ({', '.join(marks)})"),
        {"id": str(aid), "u": str(user_id), **extra},
    )
    return aid


def _column_names(engine, table: str) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}


def _action_type_check_sql(engine) -> str:
    with engine.connect() as conn:
        return conn.execute(
            T(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_audit_admin_actions_action_type'"
            )
        ).scalar_one()


def test_up_down_up(migrated_db):
    db = migrated_db("0168")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            existing_user = _insert_user(conn)
            existing_audit = _insert_audit(conn, existing_user)
        assert "usage_visibility" not in _column_names(engine, "users")
        assert "cost_usd" not in _column_names(engine, "audit_tool_calls")
        assert "continues_audit_event_id" not in _column_names(engine, "audit_tool_calls")

        command.upgrade(db.cfg, "0169")
        with engine.begin() as conn:
            # An existing user sees nothing; an existing audit row has no snapshot.
            assert (
                conn.execute(
                    T("SELECT usage_visibility FROM users WHERE id = :i"), {"i": str(existing_user)}
                ).scalar_one()
                == "none"
            )
            row = conn.execute(
                T(
                    "SELECT cost_usd, cost_partial, cost_details FROM audit_tool_calls "
                    "WHERE id = :i"
                ),
                {"i": str(existing_audit)},
            ).one()
            assert tuple(row) == (None, None, None)
            assert (
                conn.execute(
                    T("SELECT continues_audit_event_id FROM audit_tool_calls WHERE id = :i"),
                    {"i": str(existing_audit)},
                ).scalar_one()
                is None
            )
            # The three values are accepted, with exact NUMERIC round trip.
            for value in ("none", "tokens", "tokens_and_cost"):
                _insert_user(conn, value)
            conn.execute(
                T(
                    "UPDATE audit_tool_calls SET cost_usd = 0.01234567, cost_partial = false "
                    "WHERE id = :i"
                ),
                {"i": str(existing_audit)},
            )
            from decimal import Decimal

            assert conn.execute(
                T("SELECT cost_usd FROM audit_tool_calls WHERE id = :i"),
                {"i": str(existing_audit)},
            ).scalar_one() == Decimal("0.01234567")
        # A value outside the closed set is refused by the database.
        for bogus in ("everything", "", "TOKENS"):
            with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
                _insert_user(conn, bogus)
        # The new admin action type is accepted.
        assert "user_usage_visibility_changed" in _action_type_check_sql(engine)

        command.downgrade(db.cfg, "0168")
        assert "usage_visibility" not in _column_names(engine, "users")
        assert not {
            "cost_usd",
            "cost_partial",
            "cost_details",
            "continues_audit_event_id",
        } & _column_names(engine, "audit_tool_calls")
        assert "user_usage_visibility_changed" not in _action_type_check_sql(engine)
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT count(*) FROM audit_tool_calls WHERE id = :i"),
                    {"i": str(existing_audit)},
                ).scalar_one()
                == 1
            )

        command.upgrade(db.cfg, "0169")
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT usage_visibility FROM users WHERE id = :i"), {"i": str(existing_user)}
                ).scalar_one()
                == "none"
            )
    finally:
        engine.dispose()


def test_models_declare_the_columns_with_their_types():
    cols = AuditEvent.__table__.c
    assert isinstance(cols.cost_usd.type, sqlalchemy.Numeric)
    assert not isinstance(cols.cost_usd.type, sqlalchemy.Float)
    assert (cols.cost_usd.type.precision, cols.cost_usd.type.scale) == (18, 8)
    assert isinstance(cols.cost_partial.type, sqlalchemy.Boolean)
    assert isinstance(cols.cost_details.type, postgresql.JSONB)
    assert all(cols[c].nullable for c in ("cost_usd", "cost_partial", "cost_details"))
    assert isinstance(cols.continues_audit_event_id.type, postgresql.UUID)
    assert cols.continues_audit_event_id.nullable
    assert cols.continues_audit_event_id.foreign_keys == set()  # no FK: append-only table


def test_the_enum_carries_the_action_type():
    assert AdminActionType.USER_USAGE_VISIBILITY_CHANGED.value == "user_usage_visibility_changed"
