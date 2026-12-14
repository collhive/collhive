"""Migration 0176 - service authoring. A real up / down / up on a
fresh schema: version numbers (backfilled by creation order, set on insert by the trigger,
unique per service), the published revision (backfilled to the newest succeeded one, its CHECK,
ON DELETE SET NULL), the write-only ``service_secrets`` table (name CHECK, cascade) and the
five new audit action types; the downgrade drops all of it while services and revisions survive."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy
from alembic import command

from backend.db.constants import (
    AdminActionType,
)

T = sqlalchemy.text
ACTION_CHECK = "ck_audit_admin_actions_action_type"
NEW_ACTIONS = (
    "service_published",
    "service_secret_set",
    "service_secret_cleared",
    "service_tried",
    "service_container_stopped",
)


def _refused(engine, sql: str, **params) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params)
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _revision(conn, service, source_hash, *, status, created, finished=None):
    rid = uuid.uuid4()
    conn.execute(
        T(
            "INSERT INTO service_revisions (id, service_id, source, source_hash, image_hash, "
            "runtime, status, created_at, finished_at) VALUES (:r, :s, '', :h, :h, 'python', "
            ":st, :c, :f)"
        ),
        {"r": rid, "s": service, "h": source_hash, "st": status, "c": created, "f": finished},
    )
    return rid


def _audit_checks(engine) -> None:
    admin = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T(
                "INSERT INTO users (id, email, display_name, sso_subject, role) "
                "VALUES (:i, 'a@x.test', 'A', 's-a', 'admin')"
            ),
            {"i": admin},
        )
    row = (
        "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, confirmed_payload, "
        "status) VALUES (gen_random_uuid(), :a, 'service_published', CAST(:p AS jsonb), "
        "'confirmed')"
    )
    assert not _refused(engine, row, a=None, p='{"automatic": true}')
    assert _refused(engine, row, a=None, p="{}")  # a human action needs its admin
    assert _refused(engine, row, a=None, p='{"automatic": false}')
    assert not _refused(engine, row, a=admin, p="{}")
    assert _refused(engine, row, a=admin, p='{"automatic": true}')  # automatic means no admin
    # Only an action type that can be automatic may have no admin.
    other = row.replace("'service_published'", "'service_updated'")
    assert _refused(engine, other, a=None, p='{"automatic": true}')
    assert not _refused(engine, other, a=admin, p='{"automatic": true}')  # a payload key alone


def test_up_down_up_numbers_published_pointer_secrets_and_audit_types(migrated_db):
    for name in NEW_ACTIONS:
        assert name in {a.value for a in AdminActionType}
    db = migrated_db("0175")
    engine = sqlalchemy.create_engine(db.sync_url)

    def constraint_text(name: str) -> str:
        with engine.begin() as conn:
            return conn.execute(
                T("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
                {"n": name},
            ).scalar_one()

    def columns(table: str) -> set[str]:
        return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}

    first, second, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    base = datetime(2026, 10, 1, tzinfo=UTC)
    try:
        assert "number" not in columns("service_revisions")
        assert "published_revision_id" not in columns("services")
        assert "service_published" not in constraint_text(ACTION_CHECK)
        with engine.begin() as conn:
            for sid, label in ((first, "First"), (second, "Second"), (third, "Third")):
                conn.execute(
                    T(
                        "INSERT INTO mcp_servers (id, display_name, kind) "
                        "VALUES (:i, :n, 'service')"
                    ),
                    {"i": sid, "n": label},
                )
                # `first` has the source whose hash is h2 below (the 0176 backfill prefers
                # the succeeded revision of the service's CURRENT source).
                conn.execute(
                    T("INSERT INTO services (id, runtime, source) VALUES (:i, 'python', :src)"),
                    {"i": sid, "src": "current code" if sid in (first, third) else ""},
                )
            h1, h2, h3 = hashlib.sha256(b"current code").hexdigest(), "2" * 64, "3" * 64
            r1 = _revision(
                conn,
                first,
                h1,
                status="succeeded",
                created=base,
                finished=base + timedelta(minutes=1),
            )
            r2 = _revision(
                conn,
                first,
                h2,
                status="succeeded",
                created=base + timedelta(hours=1),
                finished=base + timedelta(hours=1, minutes=1),
            )
            _revision(
                conn,
                first,
                h3,
                status="failed",
                created=base + timedelta(hours=2),
                finished=base + timedelta(hours=2, minutes=1),
            )
            _revision(
                conn,
                second,
                h1,
                status="failed",
                created=base,
                finished=base + timedelta(minutes=1),
            )

            # `third`: its source matches no revision, so the newest succeeded wins.
            t1 = _revision(
                conn,
                third,
                "7" * 64,
                status="succeeded",
                created=base,
                finished=base + timedelta(minutes=1),
            )
            t2 = _revision(
                conn,
                third,
                "8" * 64,
                status="succeeded",
                created=base + timedelta(hours=1),
                finished=base + timedelta(hours=1, minutes=1),
            )

        command.upgrade(db.cfg, "0176")
        assert "number" in columns("service_revisions")
        assert {"published_revision_id", "published_at", "published_by"} <= columns("services")
        assert "service_secrets" in sqlalchemy.inspect(engine).get_table_names()
        for name in NEW_ACTIONS:
            assert name in constraint_text(ACTION_CHECK)
        with engine.begin() as conn:
            numbers = (
                conn.execute(
                    T(
                        "SELECT number FROM service_revisions WHERE service_id = :s "
                        "ORDER BY created_at"
                    ),
                    {"s": first},
                )
                .scalars()
                .all()
            )
            assert numbers == [1, 2, 3]  # backfilled by creation order
            # A service keeps serving what it served: the succeeded revision of its
            # CURRENT source (r1, though r2 is newer) ...
            row = conn.execute(
                T("SELECT published_revision_id, published_at FROM services WHERE id = :s"),
                {"s": first},
            ).one()
            assert row.published_revision_id == r1
            assert row.published_at == base + timedelta(minutes=1)
            # ... else its newest succeeded one.
            assert (
                conn.execute(
                    T("SELECT published_revision_id FROM services WHERE id = :s"), {"s": third}
                ).scalar_one()
                == t2
            )
            del r2, t1
            # No succeeded revision: nothing published.
            nothing = conn.execute(
                T("SELECT published_revision_id FROM services WHERE id = :s"), {"s": second}
            ).scalar_one()
            assert nothing is None
            # The trigger numbers an insert that names no number, per service.
            fresh = _revision(
                conn, first, "4" * 64, status="queued", created=base + timedelta(days=1)
            )
            other = _revision(
                conn, second, "5" * 64, status="queued", created=base + timedelta(days=1)
            )
            assert (
                conn.execute(
                    T("SELECT number FROM service_revisions WHERE id = :r"), {"r": fresh}
                ).scalar_one()
                == 4
            )
            assert (
                conn.execute(
                    T("SELECT number FROM service_revisions WHERE id = :r"), {"r": other}
                ).scalar_one()
                == 2
            )

        # A number is unique within a service.
        assert _refused(
            engine,
            "INSERT INTO service_revisions (service_id, source, source_hash, image_hash, runtime, "
            "number) VALUES (:s, '', :h, :h, 'python', 1)",
            s=first,
            h="6" * 64,
        )
        # A published revision needs its time.
        assert _refused(
            engine,
            "UPDATE services SET published_revision_id = :r, published_at = NULL WHERE id = :s",
            r=r1,
            s=second,
        )
        # The system's own audit row has no admin and says it is automatic; any other
        # row needs an admin.
        _audit_checks(engine)
        # rebuild_of names the published revision a rebuild stands in for.
        assert "rebuild_of" in columns("service_revisions")

        # Secret names are upper-case identifiers; a service's secrets cascade away with it.
        secret = "INSERT INTO service_secrets (service_id, name, value) VALUES (:s, :n, 'x'::bytea)"
        assert not _refused(engine, secret, s=first, n="API_KEY")
        assert _refused(engine, secret, s=first, n="API_KEY")  # primary key
        assert _refused(engine, secret, s=first, n="api_key")
        assert _refused(engine, secret, s=first, n="1KEY")
        assert _refused(engine, secret, s=first, n="A-B")

        # Deleting the published revision (a prune racing a rollback) fails loudly instead
        # of silently unpublishing; deleting the whole service still cascades.
        assert _refused(engine, "DELETE FROM service_revisions WHERE id = :r", r=r1)
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT published_revision_id FROM services WHERE id = :s"), {"s": first}
                ).scalar_one()
                == r1
            )
            conn.execute(T("DELETE FROM mcp_servers WHERE id = :s"), {"s": first})
            assert conn.execute(T("SELECT count(*) FROM service_secrets")).scalar_one() == 0

        command.downgrade(db.cfg, "0175")
        assert "number" not in columns("service_revisions")
        assert "published_revision_id" not in columns("services")
        assert "service_secrets" not in sqlalchemy.inspect(engine).get_table_names()
        assert "service_published" not in constraint_text(ACTION_CHECK)
        with engine.begin() as conn:
            assert conn.execute(T("SELECT count(*) FROM services")).scalar_one() == 2
            assert conn.execute(T("SELECT count(*) FROM service_revisions")).scalar_one() == 4

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert sorted(
                conn.execute(T("SELECT number FROM service_revisions")).scalars().all()
            ) == [1, 1, 2, 2]
        assert _refused(
            engine,
            "INSERT INTO service_secrets (service_id, name, value) "
            "VALUES (:s, 'lower', 'x'::bytea)",
            s=second,
        )
    finally:
        engine.dispose()
