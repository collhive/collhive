"""Migration 0175 - service containers, the warm container's lease and the
``service_call`` trace row. A real up / down / up on a
fresh schema: the new ``services`` columns (defaults for rows that predate them,
the ranges, idle <= lifetime), the ``service_containers`` table (its CHECKs, the
one-live-row-per-revision index, the FK behaviour) and the trace event type; the
downgrade drops all of it while service rows survive."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import sqlalchemy
from alembic import command

from backend.db.constants import (
    TraceEventType,
)

T = sqlalchemy.text
TRACE_CHECK = "ck_audit_trace_events_event_type"
_HASH = "a" * 64
_OTHER = "b" * 64


def _refused(engine, sql: str, **params) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params)
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def test_up_down_up_with_defaults_checks_and_surviving_services(migrated_db):
    assert TraceEventType.SERVICE_CALL == "service_call"
    db = migrated_db("0174")
    engine = sqlalchemy.create_engine(db.sync_url)

    def constraint_text(name: str) -> str:
        with engine.begin() as conn:
            return conn.execute(
                T("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
                {"n": name},
            ).scalar_one()

    def columns(table: str) -> dict:
        return {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns(table)}

    older, svc = uuid.uuid4(), uuid.uuid4()
    try:
        assert "idle_timeout_seconds" not in columns("services")
        assert "service_containers" not in sqlalchemy.inspect(engine).get_table_names()
        assert "service_call" not in constraint_text(TRACE_CHECK)
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO mcp_servers (id, display_name, kind) "
                    "VALUES (:i, 'Older', 'service')"
                ),
                {"i": older},
            )
            conn.execute(
                T("INSERT INTO services (id, runtime) VALUES (:i, 'python')"), {"i": older}
            )

        command.upgrade(db.cfg, "0175")
        cols = columns("services")
        for name in ("idle_timeout_seconds", "max_lifetime_seconds"):
            assert cols[name]["nullable"] is False
        assert "service_call" in constraint_text(TRACE_CHECK)
        with engine.begin() as conn:
            # A service that predates the columns gets the defaults.
            row = conn.execute(
                T("SELECT idle_timeout_seconds, max_lifetime_seconds FROM services")
            ).one()
            assert (row.idle_timeout_seconds, row.max_lifetime_seconds) == (900, 7200)
            conn.execute(
                T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 'New', 'service')"),
                {"i": svc},
            )
            conn.execute(T("INSERT INTO services (id, runtime) VALUES (:i, 'node')"), {"i": svc})

        update = (
            "UPDATE services SET idle_timeout_seconds = :i, max_lifetime_seconds = :l WHERE id = :s"
        )
        assert not _refused(engine, update, i=60, l=300, s=svc)
        assert not _refused(engine, update, i=86400, l=86400, s=svc)
        assert _refused(engine, update, i=59, l=7200, s=svc)  # idle below 60
        assert _refused(engine, update, i=900, l=299, s=svc)  # lifetime below 300
        assert _refused(engine, update, i=86401, l=86400, s=svc)
        assert _refused(engine, update, i=900, l=86401, s=svc)
        assert _refused(engine, update, i=1000, l=900, s=svc)  # idle above lifetime

        revision = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO service_revisions (id, service_id, source, source_hash, "
                    "image_hash, runtime) VALUES (:r, :s, '', :h, :h, 'node')"
                ),
                {"r": revision, "s": svc, "h": _HASH},
            )
        base = (
            "INSERT INTO service_containers (id, service_id, revision_id, image_hash, "
            "source_hash, config_hash, status, sandbox_id, ended_reason, ended_at) "
            "VALUES (gen_random_uuid(), :s, :r, :h, :h, :h, :st, :sb, :er, {})"
        )
        live = {"s": svc, "r": revision, "h": _HASH, "er": None}
        assert not _refused(engine, base.format("NULL"), **live, st="starting", sb=None)
        # One live container per (service, revision): the index that resolves races.
        assert _refused(engine, base.format("NULL"), **live, st="starting", sb=None)
        assert _refused(engine, base.format("NULL"), **live, st="running", sb="abc")
        # An ended one does not count, and needs its reason and time together.
        ended = {**live, "er": "replaced"}
        assert not _refused(engine, base.format("now()"), **ended, st="ended", sb="abc")
        assert not _refused(engine, base.format("now()"), **ended, st="ended", sb="abc")
        assert _refused(engine, base.format("NULL"), **ended, st="ended", sb="abc")
        assert _refused(
            engine, base.format("now()"), **{**ended, "er": "bogus"}, st="ended", sb="x"
        )
        assert _refused(engine, base.format("now()"), **live, st="ended", sb="abc")
        other_revision = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO service_revisions (id, service_id, source, source_hash, "
                    "image_hash, runtime) VALUES (:r, :s, '', :h, :h, 'node')"
                ),
                {"r": other_revision, "s": svc, "h": _OTHER},
            )
        # A second revision has its own live container; running needs a sandbox.
        assert _refused(
            engine, base.format("NULL"), **{**live, "r": other_revision}, st="running", sb=None
        )
        assert not _refused(
            engine, base.format("NULL"), **{**live, "r": other_revision}, st="running", sb="def"
        )
        assert _refused(engine, base.format("NULL"), **{**live, "h": "XYZ"}, st="starting", sb=None)
        assert _refused(engine, base.format("NULL"), **live, st="paused", sb=None)

        # A sandbox is "released" only on an ended row (a replaced one stops counting).
        released = (
            "INSERT INTO service_containers (id, service_id, revision_id, image_hash, "
            "source_hash, config_hash, status, sandbox_id, ended_reason, ended_at, "
            "sandbox_released_at) VALUES (gen_random_uuid(), :s, :r, :h, :h, :h, :st, 'x', "
            ":er, :ea, now())"
        )
        assert _refused(
            engine, released, s=svc, r=other_revision, h=_HASH, st="running", er=None, ea=None
        )
        assert not _refused(
            engine,
            released,
            s=svc,
            r=other_revision,
            h=_HASH,
            st="ended",
            er="replaced",
            ea=datetime.now(UTC),
        )

        # A pruned revision does not take its container row with it.
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM service_revisions WHERE id = :r"), {"r": other_revision})
            kept = conn.execute(
                T("SELECT revision_id FROM service_containers WHERE sandbox_id = 'def'")
            ).one()
            assert kept.revision_id is None
            # Deleting the service takes its containers.
            conn.execute(T("DELETE FROM mcp_servers WHERE id = :s"), {"s": svc})
            assert conn.execute(T("SELECT count(*) FROM service_containers")).scalar_one() == 0

        command.downgrade(db.cfg, "0174")
        assert "idle_timeout_seconds" not in columns("services")
        assert "max_lifetime_seconds" not in columns("services")
        assert "service_containers" not in sqlalchemy.inspect(engine).get_table_names()
        assert "service_call" not in constraint_text(TRACE_CHECK)
        with engine.begin() as conn:
            assert conn.execute(T("SELECT count(*) FROM services")).scalar_one() == 1

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            row = conn.execute(
                T("SELECT idle_timeout_seconds, max_lifetime_seconds FROM services")
            ).one()
            assert (row.idle_timeout_seconds, row.max_lifetime_seconds) == (900, 7200)
    finally:
        engine.dispose()
