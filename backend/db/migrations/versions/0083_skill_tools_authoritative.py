"""skill_tools becomes authoritative; drop the legacy skills columns.

Revision ID: 0083
Revises: 0082
Create Date: 2026-08-27

Migration 0081 added ``skill_tools`` and backfilled one row per skill,
additive-only. Migration 0082 wired dispatch to READ ``skill_tools``, falling
back to the legacy ``skills.mcp_server_id``/``mcp_tool`` binding for a skill
with no declared rows. A later change removes that fallback in application code (a
skill with no declared tools now offers nothing — see
``backend/agents/groups/base.py``) and completes the "contract" half of the
expand/migrate/contract sequence here, in schema:

  1. ``skill_tools`` gains a nullable ``mutating`` column — the **admin
     override**, moved from ``skills.mutating`` (see "Why mutating moves"
     below).
  2. Every existing ``skill_tools`` row is backfilled with its owning
     skill's current ``skills.mutating`` value (byte-identical to legacy
     classification for every skill migrated by 0081's backfill, since each
     such skill has exactly one ``skill_tools`` row equal to its own legacy
     binding).
  3. ``skills.mcp_server_id`` / ``skills.mcp_tool`` / ``skills.mutating``
     are DROPPED. Per the maintainer (2026-08-27), backward compatibility is
     explicitly out of scope — the only deployment is a
     dev/demo instance that can be wiped and re-seeded — so this migration
     is destructive by design rather than staged behind a compatibility
     window.

Why ``mutating`` moves to the join row (not just a table move)
-----------------------------------------------------------------
``skills.mutating`` was never a cached inference that happened to live on
the skill — it is an explicit, admin-managed classification override (see
``backend/mcp_client/mutating.py``'s ``reclassify_null_skills_for_server``, which
deliberately never touches a non-NULL value). Before that, a skill carried at
most one ``(mcp_server_id, mcp_tool)`` pair, so ``skills.mutating`` was
already, in effect, per-declaration — there was only ever one declaration.
The new model makes a skill's declared set a LIST (one ``skill_tools`` row per
declared pair), and a single ``skills.mutating`` column has no way to carry
a *different* override for each entry in that list: every declared tool but
the first would have had no override available at all and would always have
fallen through to live ``infer_mutating`` at dispatch, regardless of what an
admin wanted. Moving the override onto ``skill_tools`` — keyed by the same
``(skill_id, mcp_server_id, mcp_tool)`` uniqueness the table already
enforces, so it stays scoped to one skill's one declaration, not to the bare
``(mcp_server_id, mcp_tool)`` pair — gives every declared tool on a skill,
not just the first, an independently admin-editable override.

What this does NOT do: the override is scoped to a *declaration*
(``skill_id`` + pair), not to the bare ``(mcp_server_id, mcp_tool)`` pair.
A second skill that separately declares the SAME ``(mcp_server_id,
mcp_tool)`` pair gets its OWN ``skill_tools`` row and does not inherit the
first skill's override — each skill's declaration of that pair falls back
to live ``infer_mutating`` independently unless that skill's own row is
also given an explicit override. This is a known limitation, deliberately not fixed here: a second
skill declaring the same (server, tool) pair bypasses the override. It
needs a decision before the admin skill editor ships.

Backfill
--------
One UPDATE, no per-row Python loop needed (unlike 0081's INSERT backfill,
which had to synthesize a new UUID per row): every ``skill_tools`` row
already exists (from 0081), so this just copies ``skills.mutating`` onto
each of that skill's rows via a correlated UPDATE...FROM. Multiple
``skill_tools`` rows for one skill (only possible if an admin declared
additional tools between 0081 shipping and this migration running — an
edge case on the ONLY deployment, which is dev/demo and reseedable) all
receive the SAME value their parent skill currently carries; this is a
one-time migration snapshot, not an ongoing invariant — after this
migration, each row's ``mutating`` is independently admin-editable.

Downgrade — lossy by design, not round-tripping
------------------------------------------------
Restoring ``skills.mcp_server_id``/``mcp_tool``/``mutating`` from
``skill_tools`` requires picking ONE row per skill when a skill has more
than one declared tool. This migration picks the OLDEST ``skill_tools`` row
(``ORDER BY created_at, id``) as that skill's "primary" legacy binding —
mirroring 0081's own backfill order — and, like the majority of downgrade
paths in this repo, this one is exercised once, for a clean
upgrade→downgrade→upgrade CI check, not as a genuine data-preserving
rollback: any tool a skill declared
BEYOND that first row is silently lost on downgrade. This is documented
here rather than pretended away, per the explicit no-backward-compatibility
decision above (2026-08-27) — an operator who needs a real rollback with no
data loss must restore from a backup taken before this migration ran, not
rely on ``alembic downgrade``.

A skill with ZERO ``skill_tools`` rows (legal now — see
``backend/services/skills.py::create_skill``'s validation, which rejects an
empty declared set on CREATE, but a row could still reach zero via some
other path) cannot be assigned a value for the historical NOT NULL
``mcp_server_id``/``mcp_tool`` columns at all. Mirroring migration 0081's
"fail loudly on a violated assumption" posture, downgrade RAISES rather
than silently leaving those columns NULL (which the historical schema never
allowed) or fabricating a value.
"""

import logging

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0083"
down_revision = "0082"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_SKILLS = "skills"
_SKILL_TOOLS = "skill_tools"
_FK_SKILLS_MCP_SERVER = "fk_skills_mcp_server_id"


def upgrade() -> None:
    conn = op.get_bind()

    # 1. Add the nullable override column.
    op.add_column(_SKILL_TOOLS, sa.Column("mutating", sa.Boolean(), nullable=True))

    # 2. Backfill every skill_tools row from its owning skill's CURRENT
    #    mutating value (read before the column is dropped below).
    result = conn.execute(
        sa.text(
            f"""
            UPDATE {_SKILL_TOOLS} st
            SET mutating = s.mutating
            FROM {_SKILLS} s
            WHERE st.skill_id = s.id
            """
        )
    )
    logger.warning(
        "skill_tools.mutating backfill: updated %s row(s) from their owning skill's "
        "current mutating value.",
        result.rowcount,
    )

    # 3. Drop the legacy skills columns (destructive — see module docstring).
    op.drop_constraint(_FK_SKILLS_MCP_SERVER, _SKILLS, type_="foreignkey")
    op.drop_column(_SKILLS, "mcp_server_id")
    op.drop_column(_SKILLS, "mcp_tool")
    op.drop_column(_SKILLS, "mutating")


def downgrade() -> None:
    conn = op.get_bind()

    # 1. Re-add the legacy columns, nullable for now so we can backfill.
    op.add_column(_SKILLS, sa.Column("mcp_server_id", UUID(as_uuid=True), nullable=True))
    op.add_column(_SKILLS, sa.Column("mcp_tool", sa.Text(), nullable=True))
    op.add_column(_SKILLS, sa.Column("mutating", sa.Boolean(), nullable=True))

    # 2. Fail loudly if any skill has zero skill_tools rows — see the module
    #    docstring's "Downgrade" section. There is no historically-valid
    #    value to backfill NOT NULL mcp_server_id/mcp_tool with in that case.
    offenders = conn.execute(
        sa.text(
            f"""
            SELECT s.id, s.name
            FROM {_SKILLS} s
            LEFT JOIN {_SKILL_TOOLS} st ON st.skill_id = s.id
            WHERE st.id IS NULL
            """
        )
    ).fetchall()
    if offenders:
        detail = ", ".join(f"{row.id} ({row.name!r})" for row in offenders)
        raise RuntimeError(
            "0083 downgrade: found skill(s) with zero skill_tools rows — cannot "
            f"reconstruct the historical NOT NULL mcp_server_id/mcp_tool: {detail}"
        )

    # 3. Backfill from each skill's OLDEST skill_tools row (lossy for a
    #    multi-tool skill — see module docstring). DISTINCT ON picks exactly
    #    one row per skill_id, ordered oldest-first.
    conn.execute(
        sa.text(
            f"""
            UPDATE {_SKILLS} s
            SET mcp_server_id = picked.mcp_server_id,
                mcp_tool = picked.mcp_tool,
                mutating = picked.mutating
            FROM (
                SELECT DISTINCT ON (skill_id) skill_id, mcp_server_id, mcp_tool, mutating
                FROM {_SKILL_TOOLS}
                ORDER BY skill_id, created_at, id
            ) AS picked
            WHERE s.id = picked.skill_id
            """
        )
    )

    # 4. Enforce NOT NULL now that every row is populated, and restore the FK.
    op.alter_column(_SKILLS, "mcp_server_id", nullable=False)
    op.alter_column(_SKILLS, "mcp_tool", nullable=False)
    op.create_foreign_key(
        _FK_SKILLS_MCP_SERVER,
        _SKILLS,
        "mcp_servers",
        ["mcp_server_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    # 5. Drop the join-row override column.
    op.drop_column(_SKILL_TOOLS, "mutating")
