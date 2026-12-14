"""Migration 0164 - the Employee Tool Calls search indexes: a real
up/down/up. pg_trgm and the four indexes exist after upgrade, the indexes (not
the extension) are gone after downgrade, and the query planner actually uses a
trigram index for an ``ILIKE '%term%'``."""

from __future__ import annotations

import sqlalchemy
from alembic import command

T = sqlalchemy.text
INDEXES = {
    "ix_audit_tool_calls_mcp_tool_trgm": "gin_trgm_ops",
    "ix_audit_tool_calls_skill_name_trgm": "gin_trgm_ops",
    "ix_audit_tool_calls_mcp_server_trgm": "gin_trgm_ops",
    "ix_audit_tool_calls_user_id_timestamp": '(user_id, "timestamp")',
}


def _defs(engine) -> dict[str, str]:
    with engine.connect() as conn:
        rows = conn.execute(
            T("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'audit_tool_calls'")
        ).all()
    return {n: d for n, d in rows if n in INDEXES}


def _has_trgm(engine) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(T("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")).scalar()
        )


def test_up_down_up_creates_and_drops_the_search_indexes(migrated_db):
    db = migrated_db("0163")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert _defs(engine) == {}

        command.upgrade(db.cfg, "0164")
        defs = _defs(engine)
        assert set(defs) == set(INDEXES)
        assert _has_trgm(engine)
        for name, needle in INDEXES.items():
            assert needle in defs[name], (name, defs[name])
        for name in INDEXES:
            if name.endswith("_trgm"):
                assert "USING gin" in defs[name]

        command.downgrade(db.cfg, "0163")
        assert _defs(engine) == {}
        assert _has_trgm(engine)  # the extension is left in place

        command.upgrade(db.cfg, "0164")
        assert set(_defs(engine)) == set(INDEXES)
    finally:
        engine.dispose()


def test_planner_uses_the_trigram_index_for_ilike(migrated_db):
    db = migrated_db("head")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES ('00000000-0000-0000-0000-000000000001', "
                    "'a@t.local', 'A', 'sub-a', 'user')"
                )
            )
            conn.execute(
                T(
                    "INSERT INTO audit_tool_calls "
                    "(id, user_id, user_role, mcp_tool, status, timestamp) "
                    "SELECT gen_random_uuid(), '00000000-0000-0000-0000-000000000001', 'user', "
                    "'tool_' || g, 'success', now() - (g || ' seconds')::interval "
                    "FROM generate_series(1, 20000) g"
                )
            )
            conn.execute(T("ANALYZE audit_tool_calls"))
            plan = "\n".join(
                r[0]
                for r in conn.execute(
                    T(
                        "EXPLAIN SELECT id FROM audit_tool_calls "
                        "WHERE mcp_tool ILIKE '%zzzzq%' ESCAPE '\\' "
                        "AND timestamp >= now() - interval '30 days' "
                        "ORDER BY timestamp DESC, id DESC LIMIT 101"
                    )
                )
            )
            conn.rollback()
        assert "ix_audit_tool_calls_mcp_tool_trgm" in plan, plan
    finally:
        engine.dispose()
