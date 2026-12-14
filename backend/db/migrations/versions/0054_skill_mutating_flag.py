"""Add skills.mutating (Boolean, nullable) + backfill from wrapper HTTP method.

Revision ID: 0054
Revises: 0053
Create Date: 2026-07-01

Changes:
  Adds a nullable ``mutating`` BOOLEAN column to ``skills``.  The column stores
  a tri-state classification:
    - ``false``  — read-only tool (HTTP GET / HEAD / OPTIONS)
    - ``true``   — mutating tool  (HTTP POST / PUT / PATCH / DELETE)
    - ``null``   — unclassified   (native MCP, local, CLI, or method unknown)

  Backfill (upgrade only):
    For every existing skill whose MCP server is a wrapper with HTTP transport,
    look up the bound operation by name in ``api_wrappers.operations`` JSONB and
    derive the flag from the ``method`` field.  Skills bound to non-wrapper
    servers, CLI wrappers, or wrapper operations without a determinable method
    remain ``null``.

  The backfill runs inline in upgrade() using a SQLAlchemy core expression so
  it works inside the Alembic migration context (no async session required).

Reversible: downgrade drops the column.
"""

from alembic import op
import sqlalchemy as sa

revision = "0054"
down_revision = "0053"
branch_labels = None
depends_on = None

_SKILLS = "skills"
_MCP_SERVERS = "mcp_servers"
_API_WRAPPERS = "api_wrappers"

# HTTP method sets — mirrors backend/constants.py (copied here to avoid
# importing application code inside a migration, which is an Alembic anti-pattern).
_READ_ONLY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def upgrade() -> None:
    # 1. Add the nullable column (all existing rows get NULL by default).
    op.add_column(
        _SKILLS,
        sa.Column("mutating", sa.Boolean(), nullable=True),
    )

    # 2. Backfill: for wrapper/HTTP skills, derive from the bound operation's method.
    #
    # We use the raw DBAPI connection (op.get_bind()) so this runs synchronously
    # inside the migration transaction — no async session needed.
    conn = op.get_bind()

    # Fetch all skills with their server kind and (for wrapper servers) the
    # matching wrapper transport + operations JSONB.
    rows = conn.execute(
        sa.text(
            """
            SELECT
                s.id              AS skill_id,
                s.mcp_tool        AS mcp_tool,
                ms.kind           AS server_kind,
                aw.transport      AS wrapper_transport,
                aw.operations     AS operations
            FROM skills s
            JOIN mcp_servers ms ON ms.id = s.mcp_server_id
            LEFT JOIN api_wrappers aw ON aw.mcp_server_id = s.mcp_server_id
            """
        )
    ).fetchall()

    for row in rows:
        skill_id = row[0]
        mcp_tool = row[1]
        server_kind = row[2]
        wrapper_transport = row[3]
        operations = row[4]  # list[dict] or None

        # Only wrapper/http skills get a non-null inference.
        if server_kind != "wrapper":
            continue
        if wrapper_transport != "http":
            continue
        if not operations:
            continue

        # Find the operation by name.
        op_dict = next(
            (o for o in operations if isinstance(o, dict) and o.get("name") == mcp_tool),
            None,
        )
        if op_dict is None:
            continue

        method: str = (op_dict.get("method") or "").upper()
        if method in _READ_ONLY_METHODS:
            mutating_value = False
        elif method in _MUTATING_METHODS:
            mutating_value = True
        else:
            continue  # unknown method — leave null

        conn.execute(
            sa.text("UPDATE skills SET mutating = :val WHERE id = :id"),
            {"val": mutating_value, "id": skill_id},
        )


def downgrade() -> None:
    op.drop_column(_SKILLS, "mutating")
