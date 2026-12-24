"""Answer detail level: a nullable setting on users and groups.

Revision ID: 0213
Revises: 0212
Create Date: 2026-12-24

Adds ``users.detail_level`` and ``groups.detail_level`` (``plain | balanced | technical``,
NULL = not set), each with a CHECK. NULL on every existing row, so no answering prompt
changes on upgrade.

``ck_audit_admin_actions_action_type`` gains ``user_detail_level_changed`` and
``group_detail_level_changed``: the allowed set is read from the constraint itself (as 0210
did) and the downgrade removes the values and leaves the constraint NOT VALID (the audit
table is append-only).

Reversible: the downgrade drops the CHECKs and the columns.
"""

from __future__ import annotations

import re

import sqlalchemy as sa
from alembic import op

revision = "0213"
down_revision = "0212"
branch_labels = None
depends_on = None

_ADMIN_TABLE = "audit_admin_actions"
_ADMIN_CK = "ck_audit_admin_actions_action_type"
_NEW = ("user_detail_level_changed", "group_detail_level_changed")
# Frozen as literals, never imported from application code.
_LEVELS = "'plain', 'balanced', 'technical'"
_TABLES = (("users", "ck_users_detail_level"), ("groups", "ck_groups_detail_level"))


def _allowed_actions() -> list[str]:
    row = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
                "JOIN pg_class t ON t.oid = c.conrelid "
                "WHERE c.conname = :n AND t.relname = :t"
            ),
            {"n": _ADMIN_CK, "t": _ADMIN_TABLE},
        )
        .scalar_one()
    )
    return re.findall(r"'([a-z0-9_]+)'", row)


def _set_actions(values: list[str], *, not_valid: bool = False) -> None:
    csv = ", ".join(f"'{v}'" for v in values)
    op.execute(f'ALTER TABLE "{_ADMIN_TABLE}" DROP CONSTRAINT "{_ADMIN_CK}"')
    op.execute(
        f'ALTER TABLE "{_ADMIN_TABLE}" ADD CONSTRAINT "{_ADMIN_CK}" '
        f"CHECK (action_type IN ({csv})){' NOT VALID' if not_valid else ''}"
    )


def upgrade() -> None:
    for table, check in _TABLES:
        op.add_column(table, sa.Column("detail_level", sa.Text(), nullable=True))
        op.create_check_constraint(
            check, table, f"detail_level IS NULL OR detail_level IN ({_LEVELS})"
        )
    current = _allowed_actions()
    _set_actions(current + [v for v in _NEW if v not in current])


def downgrade() -> None:
    _set_actions([v for v in _allowed_actions() if v not in _NEW], not_valid=True)
    for table, check in _TABLES:
        op.drop_constraint(check, table, type_="check")
        op.drop_column(table, "detail_level")
