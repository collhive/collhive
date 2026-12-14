"""Migration 0136 — the ``llm_refused`` trace event type.

Its own module (the 0130 / 0134 / 0135 tests' reasoning: the shared
migration contract tests are appended to at the end of one file by every
migration). Fresh schema, the
assigned test database, a real up/down/up.
"""

from __future__ import annotations

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
_INSERT = (
    "INSERT INTO audit_trace_events (id, audit_event_id, sequence, event_type, actor) "
    "VALUES (gen_random_uuid(), gen_random_uuid(), 0, :e, 'subagent')"
)


def test_0136_accepts_llm_refused_and_the_downgrade_keeps_the_row(migrated_db):
    db = migrated_db("0135")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_audit_trace_events_event_type"):
            with engine.begin() as conn:
                conn.execute(T(_INSERT), {"e": "llm_refused"})

        command.upgrade(db.cfg, "0136")
        with engine.begin() as conn:
            conn.execute(T(_INSERT), {"e": "llm_refused"})
            conn.execute(T(_INSERT), {"e": "llm_fallback"})  # the old set is intact
        with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_audit_trace_events_event_type"):
            with engine.begin() as conn:
                conn.execute(T(_INSERT), {"e": "llm_refused_typo"})

        command.downgrade(db.cfg, "0135")
        with engine.begin() as conn:
            kept = conn.execute(
                T("SELECT count(*) FROM audit_trace_events WHERE event_type = 'llm_refused'")
            ).scalar_one()
        assert kept == 1  # append-only: the old CHECK is NOT VALID, the row stays
        with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_audit_trace_events_event_type"):
            with engine.begin() as conn:
                conn.execute(T(_INSERT), {"e": "llm_refused"})

        command.upgrade(db.cfg, "head")
    finally:
        engine.dispose()
