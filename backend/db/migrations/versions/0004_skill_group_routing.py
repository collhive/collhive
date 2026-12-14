"""Add routing_description and enabled to skill_groups

Revision ID: 0004
Revises: 0003
Create Date: 2026-04-24

"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("skill_groups", sa.Column("routing_description", sa.Text(), nullable=True))
    op.add_column(
        "skill_groups",
        sa.Column(
            "enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )


def downgrade() -> None:
    op.drop_column("skill_groups", "enabled")
    op.drop_column("skill_groups", "routing_description")
