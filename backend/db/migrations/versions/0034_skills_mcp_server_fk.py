"""Replace skills.mcp_server TEXT with skills.mcp_server_id UUID FK → mcp_servers.id."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0034"
down_revision = "0033"


def upgrade() -> None:
    # 1. Add nullable column first so we can backfill before enforcing NOT NULL.
    op.add_column(
        "skills",
        sa.Column("mcp_server_id", UUID(as_uuid=True), nullable=True),
    )

    # 2. Backfill: match existing text name to the mcp_servers row id.
    op.execute(
        "UPDATE skills s SET mcp_server_id = m.id FROM mcp_servers m WHERE m.name = s.mcp_server"
    )

    # 3. Abort loudly if any skill could not be matched to a server.
    #    This means data is already broken — don't silently force NOT NULL.
    conn = op.get_bind()
    result = conn.execute(sa.text("SELECT name FROM skills WHERE mcp_server_id IS NULL"))
    unmatched = [row[0] for row in result]
    if unmatched:
        raise RuntimeError(
            f"Migration aborted: {len(unmatched)} skill(s) could not be matched to an "
            f"mcp_servers row by name. Fix these skills before migrating: {unmatched!r}"
        )

    # 4. Set NOT NULL now that every row is populated.
    op.alter_column("skills", "mcp_server_id", nullable=False)

    # 5. Add the FK constraint with RESTRICT so the DB enforces referential integrity.
    op.create_foreign_key(
        "fk_skills_mcp_server_id",
        "skills",
        "mcp_servers",
        ["mcp_server_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    # 6. Drop the old denormalized text column.
    op.drop_column("skills", "mcp_server")


def downgrade() -> None:
    # Reverse: re-add the text column, backfill name from id, set NOT NULL, drop FK + id column.
    op.add_column(
        "skills",
        sa.Column("mcp_server", sa.Text(), nullable=True),
    )
    op.execute(
        "UPDATE skills s SET mcp_server = m.name FROM mcp_servers m WHERE m.id = s.mcp_server_id"
    )
    op.alter_column("skills", "mcp_server", nullable=False)
    op.drop_constraint("fk_skills_mcp_server_id", "skills", type_="foreignkey")
    op.drop_column("skills", "mcp_server_id")
