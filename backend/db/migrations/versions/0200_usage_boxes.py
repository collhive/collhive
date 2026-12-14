"""Show usage becomes three independent boxes: Model, Tokens, Cost.

Revision ID: 0200
Revises: 0199
Create Date: 2026-12-05

Decision 2026-12-05: ``users.usage_visibility`` and ``groups.usage_visibility``
(``none | tokens | tokens_and_cost``) are replaced by three
``BOOLEAN NOT NULL DEFAULT false`` columns on each table - ``usage_show_model``,
``usage_show_tokens``, ``usage_show_cost`` - so any combination is valid (Cost without
Tokens included).

Upgrade backfills what people see today: ``none`` -> no box; ``tokens`` -> Tokens;
``tokens_and_cost`` -> Tokens + Cost. Model starts off everywhere, so nobody's line
changes on upgrade. Then the old column and its CHECK are dropped.

Downgrade restores the three-value column (and its CHECK) from the boxes, collapsing
what it cannot hold: Cost on -> ``tokens_and_cost``; else Tokens on -> ``tokens``; else
Model alone -> ``none`` (a lossy step: the old shape has no Model-only or Cost-only
value; Cost-only widens to ``tokens_and_cost`` rather than hiding a box that was on).
The audit event types ``user_usage_visibility_changed`` / ``group_usage_visibility_changed``
keep their names; only the payload of new rows changes shape.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0200"
down_revision = "0199"
branch_labels = None
depends_on = None

_TABLES = (
    ("users", "ck_users_usage_visibility"),
    ("groups", "ck_groups_usage_visibility"),
)
_BOXES = ("usage_show_model", "usage_show_tokens", "usage_show_cost")
# Frozen as literals, never imported from application code.
_VALUES = ("none", "tokens", "tokens_and_cost")


def upgrade() -> None:
    for table, check in _TABLES:
        for col in _BOXES:
            op.add_column(
                table,
                sa.Column(col, sa.Boolean(), nullable=False, server_default=sa.text("false")),
            )
        op.execute(
            f"UPDATE {table} SET "
            "usage_show_tokens = (usage_visibility IN ('tokens', 'tokens_and_cost')), "
            "usage_show_cost = (usage_visibility = 'tokens_and_cost')"
        )
        op.drop_constraint(check, table, type_="check")
        op.drop_column(table, "usage_visibility")


def downgrade() -> None:
    values = ", ".join(f"'{v}'" for v in _VALUES)
    for table, check in _TABLES:
        op.add_column(
            table,
            sa.Column(
                "usage_visibility", sa.Text(), nullable=False, server_default=sa.text("'none'")
            ),
        )
        op.execute(
            f"UPDATE {table} SET usage_visibility = CASE "
            "WHEN usage_show_cost THEN 'tokens_and_cost' "
            "WHEN usage_show_tokens THEN 'tokens' ELSE 'none' END"
        )
        op.create_check_constraint(check, table, f"usage_visibility IN ({values})")
        for col in _BOXES:
            op.drop_column(table, col)
