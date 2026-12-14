"""Migration 0197 - an enabled blueprint's instance gets a name of its own.

A real up / down / up on a private copy: ``automation_instances.display_name`` exists exactly
while upgraded and is NULL on every existing instance (no backfill), a blank name is refused
by its CHECK, and the trace CHECK accepts ``automation_renamed`` only while upgraded.
"""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _has_column(engine) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(
                T(
                    "SELECT count(*) FROM information_schema.columns WHERE "
                    "table_name = 'automation_instances' AND column_name = 'display_name'"
                )
            ).scalar_one()
        )


def _trace_refused(engine, event_type: str) -> bool:
    audit_id = uuid.uuid4()
    try:
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO audit_trace_events (id, audit_event_id, sequence, event_type, "
                    "actor) VALUES (:i, :a, 0, :t, 'user')"
                ),
                {"i": uuid.uuid4(), "a": audit_id, "t": event_type},
            )
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _blank_refused(engine, user_id, blueprint_id, name: str | None) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO automation_instances (id, blueprint_id, user_id, display_name) "
                    "VALUES (:i, :b, :u, :n)"
                ),
                {"i": uuid.uuid4(), "b": blueprint_id, "u": user_id, "n": name},
            )
            conn.execute(T("DELETE FROM automation_instances WHERE user_id = :u"), {"u": user_id})
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def test_up_down_up(migrated_db):
    db = migrated_db("0196")
    engine = sqlalchemy.create_engine(db.sync_url)
    user_id, blueprint_id, instance_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        assert not _has_column(engine)
        assert _trace_refused(engine, "automation_renamed")
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:i, :e, 'U', :s, 'user')"
                ),
                {"i": user_id, "e": f"{user_id}@t.local", "s": f"sub-{user_id}"},
            )
            conn.execute(
                T("INSERT INTO automations (id, display_name) VALUES (:i, 'Shared')"),
                {"i": blueprint_id},
            )
            conn.execute(
                T(
                    "INSERT INTO automation_instances (id, blueprint_id, user_id) "
                    "VALUES (:i, :b, :u)"
                ),
                {"i": instance_id, "b": blueprint_id, "u": user_id},
            )

        command.upgrade(db.cfg, "0197")
        assert _has_column(engine)
        assert not _trace_refused(engine, "automation_renamed")
        assert _trace_refused(engine, "not_a_trace_event")
        with engine.connect() as conn:
            assert (
                conn.execute(
                    T("SELECT display_name FROM automation_instances WHERE id = :i"),
                    {"i": instance_id},
                ).scalar_one()
                is None
            ), "every existing instance keeps following its blueprint"
        other = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:i, :e, 'U2', :s, 'user')"
                ),
                {"i": other, "e": f"{other}@t.local", "s": f"sub-{other}"},
            )
        assert _blank_refused(engine, other, blueprint_id, "   ")
        assert not _blank_refused(engine, other, blueprint_id, "Mine")
        assert not _blank_refused(engine, other, blueprint_id, None)

        command.downgrade(db.cfg, "0196")
        assert not _has_column(engine)
        assert _trace_refused(engine, "automation_renamed")
        command.upgrade(db.cfg, "head")
        assert _has_column(engine)
    finally:
        engine.dispose()
