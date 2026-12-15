"""The audit type of an admin restarting a service's daemons.

Revision ID: 0210
Revises: 0209
Create Date: 2026-12-16

``ck_audit_admin_actions_action_type`` gains ``service_daemons_restarted``: the allowed set is
read from the constraint itself (as 0206 did) and the downgrade removes the value and leaves the
constraint NOT VALID (the 0177 precedent: the audit table is append-only).
"""

from __future__ import annotations

import re

import sqlalchemy as sa
from alembic import op

revision = "0210"
down_revision = "0209"
branch_labels = None
depends_on = None

_ADMIN_TABLE = "audit_admin_actions"
_ADMIN_CK = "ck_audit_admin_actions_action_type"
_NEW = ("service_daemons_restarted",)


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
    current = _allowed_actions()
    _set_actions(current + [v for v in _NEW if v not in current])


def downgrade() -> None:
    _set_actions([v for v in _allowed_actions() if v not in _NEW], not_valid=True)
