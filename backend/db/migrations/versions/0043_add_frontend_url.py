"""add tenant_config.frontend_url

Revision ID: 0043
Revises: 0042
Create Date: 2026-06-17
"""

import sqlalchemy as sa
from alembic import op

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenant_config", sa.Column("frontend_url", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("tenant_config", "frontend_url")
