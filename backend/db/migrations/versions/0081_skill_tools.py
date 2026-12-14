"""skill_tools declared-tool schema (additive only).

Revision ID: 0081
Revises: 0080
Create Date: 2026-08-27

The Persona model redefines a skill from a 1:1 wrapper around a
single MCP tool into a described task with a DECLARED SET of tools. This
migration lays the schema for that ("expand" half of an expand/migrate/
contract sequence) and changes NO behaviour: ``skills.mcp_server_id`` /
``skills.mcp_tool`` stay authoritative and are still the only columns any
production code path reads. Nothing reads ``skill_tools`` yet — that comes
later, not here.

New table: ``skill_tools``
---------------------------
One row per (skill, declared tool). Columns:

  id             UUID PK
  skill_id       UUID NOT NULL, FK -> skills.id ON DELETE CASCADE
  mcp_server_id  UUID NOT NULL, FK -> mcp_servers.id ON DELETE RESTRICT
  mcp_tool       TEXT NOT NULL
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now()

Design decisions
-----------------
- **The server binds per tool, not per skill.** ``mcp_server_id`` lives on
  THIS table (not just inherited from the parent skill), so one skill's
  declared tools may span multiple MCP servers — the whole point of the
  persona-model redefinition.
- **UNIQUE (skill_id, mcp_server_id, mcp_tool)**, named
  ``uq_skill_tools_skill_server_tool``. All three columns are NOT NULL, so a
  plain UNIQUE constraint genuinely dedupes here — Postgres only treats
  NULLs as distinct-from-each-other under a UNIQUE constraint, and none of
  these columns can be NULL, so that gap does not apply. The constraint is
  scoped to ONE skill: the same (server, tool) pair legitimately appears
  under many different skills (e.g. two skills across different groups both
  declaring the same read-only lookup tool) — that is allowed by design,
  only a duplicate declaration on the SAME skill is rejected.
- **``mcp_server_id`` ON DELETE RESTRICT** — mirrors the posture already on
  ``skills.mcp_server_id`` (see migration 0001 / ``configuration.py``): a
  server that a declared tool points at cannot be silently deleted out from
  under it. Symmetric with the existing single-tool binding, not a new
  policy.
- **``skill_id`` ON DELETE CASCADE** — a skill's declared tools are owned by
  the skill; deleting the skill deletes its declarations. Deleting a skill
  already deletes its ``role_skill_assignments`` in application code
  (``services/skills.py::delete_skill``); this is the DB-level analogue for
  the new child table so that path doesn't also need an explicit
  ``skill_tools`` cleanup step.

New columns on ``skills``
--------------------------
  expects         TEXT NULL — the coarse input hint ("a file", "a date
                  range"). Free text, no validation this change.
  owner_user_id   UUID NULL, FK -> users.id ON DELETE CASCADE — personal
                  skills. NULL (the default, and the value on every existing
                  row after this migration) means "shared library skill",
                  matching today's only behaviour. ON DELETE CASCADE mirrors
                  the existing owned-resource convention for per-user rows
                  (``conversations.user_id``, ``automations.owner_user_id``,
                  ``admin_chat_conversations.user_id``): a personal skill
                  has no other owner, so deleting the owning user deletes it
                  rather than leaving it dangling or silently reassigning it
                  to the shared library by nulling it out.

  This change adds the column only — no query anywhere filters or reads it
  yet, and personal-skill visibility scoping / capability-neutrality
  enforcement are explicitly deferred.

Backfill
--------
Exactly one ``skill_tools`` row per EXISTING skill, mirroring its current
``(mcp_server_id, mcp_tool)``. Treated as the risky part of this migration
because the real deployment has ~67 skills (this repo's dev/test databases
have 0) and messy data must not be assumed away:

- **A skill whose ``mcp_server_id`` points at a server row that no longer
  exists.** Structurally this cannot happen while the migration runs:
  ``skills.mcp_server_id`` has been NOT NULL with an ``ON DELETE RESTRICT``
  foreign key to ``mcp_servers`` since migration 0001, so Postgres itself
  has continuously enforced that every skill's server reference resolves.
  The backfill still verifies this defensively (an explicit anti-join
  count, mirroring migration 0080's "fail loudly on a violated assumption"
  posture) and RAISES rather than silently dropping/skipping affected
  skills if it is ever nonzero — a nonzero count would mean the FK was
  bypassed somehow (e.g. hand-written SQL), which deserves investigation,
  not a silently incomplete backfill.
- **``mcp_tool`` is blank/empty, or names a tool absent from the server's
  current manifest.** Copied verbatim, unconditionally. ``skill_tools.
  mcp_tool`` carries no manifest-membership constraint (same as ``skills.
  mcp_tool`` today), and manifest membership can drift over time regardless
  — validating it here would be reading a *different* fact (today's live
  manifest) than what the backfill's job is (mirroring the *existing*
  binding as it stood on this row). Whether a mirrored declaration is
  currently dispatchable is unaffected by this change, since nothing reads
  ``skill_tools`` yet.
- **The same tool bound by several skills, possibly across different
  groups.** Fully legal — the UNIQUE constraint is per-skill
  (``skill_id`` is part of the key), not global. Each skill backfills its
  own row independently; no conflict.

Idempotent / cannot half-apply: the INSERT is an ``INSERT ... SELECT``
guarded by ``WHERE NOT EXISTS (SELECT 1 FROM skill_tools WHERE skill_id =
skills.id)``, so a hypothetical re-run backfills nothing further; and
Postgres DDL run through alembic's ``context.begin_transaction()`` (see
``backend/db/migrations/env.py``) makes the whole migration atomic anyway —
there is no window in which the table exists partially populated.

Reversible: downgrade drops the two ``skills`` columns (and the FK) and
drops the ``skill_tools`` table outright (which removes the backfilled rows
along with everything else — no sentinel trick needed, unlike migration
0079, because NOTHING here needs to distinguish backfilled rows from later
ones; the table simply ceases to exist on downgrade). Verified up -> down ->
up clean.
"""

import logging

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0081"
down_revision = "0080"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_SKILLS = "skills"
_SKILL_TOOLS = "skill_tools"

_FK_SKILL_TOOLS_SKILL = "fk_skill_tools_skill_id"
_FK_SKILL_TOOLS_MCP_SERVER = "fk_skill_tools_mcp_server_id"
_UNIQUE_SKILL_SERVER_TOOL = "uq_skill_tools_skill_server_tool"
_FK_SKILLS_OWNER_USER = "fk_skills_owner_user_id"


def _fail_if_dangling_server_refs(conn: sa.engine.Connection) -> None:
    """Defensive check before any backfill write — see the module docstring's
    "Backfill" section. Expected to always find zero rows given the existing
    NOT NULL + ON DELETE RESTRICT FK on skills.mcp_server_id; fails loudly
    rather than silently dropping affected skills if that ever doesn't hold."""
    offenders = conn.execute(
        sa.text(
            f"""
            SELECT s.id, s.mcp_server_id
            FROM {_SKILLS} s
            LEFT JOIN mcp_servers m ON m.id = s.mcp_server_id
            WHERE m.id IS NULL
            """
        )
    ).fetchall()
    if offenders:
        detail = ", ".join(f"{row.id} (mcp_server_id={row.mcp_server_id})" for row in offenders)
        raise RuntimeError(
            "skill_tools backfill: found skill(s) whose mcp_server_id does not "
            f"resolve to an existing mcp_servers row — should be impossible "
            f"under the existing FK, investigate before re-running: {detail}"
        )


def upgrade() -> None:
    conn = op.get_bind()

    op.create_table(
        _SKILL_TOOLS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "skill_id",
            UUID(as_uuid=True),
            sa.ForeignKey("skills.id", ondelete="CASCADE", name=_FK_SKILL_TOOLS_SKILL),
            nullable=False,
        ),
        sa.Column(
            "mcp_server_id",
            UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="RESTRICT", name=_FK_SKILL_TOOLS_MCP_SERVER),
            nullable=False,
        ),
        sa.Column("mcp_tool", sa.Text, nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "skill_id", "mcp_server_id", "mcp_tool", name=_UNIQUE_SKILL_SERVER_TOOL
        ),
    )

    op.add_column(_SKILLS, sa.Column("expects", sa.Text(), nullable=True))
    op.add_column(
        _SKILLS,
        sa.Column(
            "owner_user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE", name=_FK_SKILLS_OWNER_USER),
            nullable=True,
        ),
    )

    backfilled = _backfill_skill_tools(conn)
    if backfilled:
        logger.warning(
            "skill_tools backfill: created %s row(s), one per pre-existing skill, "
            "mirroring each skill's current (mcp_server_id, mcp_tool).",
            backfilled,
        )


def _backfill_skill_tools(conn: sa.engine.Connection) -> int:
    """Create one skill_tools row per skill lacking one. Returns the count created.

    Exposed as a standalone function (not inlined in ``upgrade()``) so tests
    can invoke it directly, twice in a row, against the same connection to
    verify idempotency without going through alembic's revision bookkeeping
    (mirrors migration 0079's ``_backfill_edges`` precedent).
    """
    # Fail loudly BEFORE any backfill write if the "server always resolves"
    # assumption doesn't hold — see the module docstring's "Backfill" section.
    _fail_if_dangling_server_refs(conn)

    result = conn.execute(
        sa.text(
            f"""
            INSERT INTO {_SKILL_TOOLS} (id, skill_id, mcp_server_id, mcp_tool, created_at)
            SELECT gen_random_uuid(), s.id, s.mcp_server_id, s.mcp_tool, now()
            FROM {_SKILLS} s
            WHERE NOT EXISTS (
                SELECT 1 FROM {_SKILL_TOOLS} st WHERE st.skill_id = s.id
            )
            RETURNING id
            """
        )
    )
    return result.rowcount


def downgrade() -> None:
    op.drop_constraint(_FK_SKILLS_OWNER_USER, _SKILLS, type_="foreignkey")
    op.drop_column(_SKILLS, "owner_user_id")
    op.drop_column(_SKILLS, "expects")
    op.drop_table(_SKILL_TOOLS)
