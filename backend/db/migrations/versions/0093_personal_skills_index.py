"""Partial index on skills.owner_user_id.

Revision ID: 0093
Revises: 0092
Create Date: 2026-09-04

Migration 0081 added ``skills.owner_user_id`` with the explicit note
that "no query anywhere filters or reads it yet" — that changes starting
this change: ``check_skill_access``'s new owner term (step 0),
``_rbac_enforce.all_skills``, ``_group_subagent.enabled_skills_for_group``,
and ``_group_subagent.declaring_non_personal_skills`` all now filter on
this column on the per-call dispatch chokepoint and on the RBAC
listing path — the chokepoint runs on every tool call in every turn,
so an unindexed filter there is a real, not theoretical, cost.

Partial (``WHERE owner_user_id IS NOT NULL``), not a plain index: personal
skills are expected to be a small minority of all ``skills`` rows for the
foreseeable future (every pre-existing row has ``owner_user_id IS NULL``,
and library skills stay the dominant authoring path) — a partial index
keeps the index itself small and cheap to maintain on every skill write,
at the size ``skills`` is at today, for future owner-scoped lookups
(``owner_user_id = :user_id``). It does not cover every query shape that
filters on this column: the per-call chokepoint's step 0
(``backend.rbac.enforce.check_skill_access``) checks an already-loaded
row's ``owner_user_id`` in Python, not via a WHERE clause, so this index
does nothing for it; the two SQL sites that DO filter on this column
(``_rbac_enforce.py``/``_group_subagent.py``'s
``or_(owner_user_id IS NULL, owner_user_id = :user_id)`` per-owner listing
filters) mix an ``IS NULL`` disjunct this partial index cannot serve with
an equality disjunct it might — whether the planner actually reaches for
it in that OR shape was not verified via ``EXPLAIN`` in this change, at a
table size where it would not show up anyway.

No other schema change — see the requirement: "an index on
skills.owner_user_id (partial, WHERE owner_user_id IS NOT NULL); no other
schema change."
"""

from alembic import op
import sqlalchemy as sa

revision = "0093"
down_revision = "0092"
branch_labels = None
depends_on = None

_TABLE = "skills"
_COLUMN = "owner_user_id"
_INDEX = "ix_skills_owner_user_id_personal"


def upgrade() -> None:
    op.create_index(
        _INDEX,
        _TABLE,
        [_COLUMN],
        postgresql_where=sa.text(f"{_COLUMN} IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
