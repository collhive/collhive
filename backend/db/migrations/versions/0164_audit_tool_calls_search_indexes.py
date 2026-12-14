"""Search indexes for the Employee Tool Calls search.

Revision ID: 0164
Revises: 0163
Create Date: 2026-10-28

``GET /api/admin/audit/events?q=`` is a case-insensitive substring match over
names. On ~1M rows a ``q`` that matched little or nothing walked the whole
window by timestamp (3-5 s). This adds what the planner needs to answer it from
indexes:

- ``pg_trgm`` (trusted since PG13: the database owner can create it) and GIN
  ``gin_trgm_ops`` indexes on ``audit_tool_calls.mcp_tool``, ``skill_name`` and
  ``mcp_server`` (the name recorded at the call), which serve ``ILIKE '%term%'``
  directly;
- ``(user_id, timestamp)``, which the user-name match (``user_id = ANY(...)``)
  and the ``user_id`` filter use. ``user_id`` had no index at all.

Plain ``CREATE INDEX`` takes a lock that blocks audit writes while it builds;
the migration runs at container start, before the app takes traffic.

Downgrade: drops the indexes. The extension stays (other things may use it).
"""

from __future__ import annotations

from alembic import op

revision = "0164"
down_revision = "0163"
branch_labels = None
depends_on = None

TRGM_COLUMNS = ("mcp_tool", "skill_name", "mcp_server")


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    for col in TRGM_COLUMNS:
        op.create_index(
            f"ix_audit_tool_calls_{col}_trgm",
            "audit_tool_calls",
            [col],
            postgresql_using="gin",
            postgresql_ops={col: "gin_trgm_ops"},
        )
    op.create_index(
        "ix_audit_tool_calls_user_id_timestamp", "audit_tool_calls", ["user_id", "timestamp"]
    )


def downgrade() -> None:
    op.drop_index("ix_audit_tool_calls_user_id_timestamp", table_name="audit_tool_calls")
    for col in reversed(TRGM_COLUMNS):
        op.drop_index(f"ix_audit_tool_calls_{col}_trgm", table_name="audit_tool_calls")
