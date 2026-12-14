"""Add OIDC discovery fields to tenant_config

Revision ID: 0008
Revises: 0007
Create Date: 2026-05-04

"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenant_config", sa.Column("oidc_issuer", sa.Text(), nullable=True))
    op.add_column("tenant_config", sa.Column("oidc_client_id", sa.Text(), nullable=True))
    op.add_column(
        "tenant_config",
        sa.Column(
            "oidc_scopes",
            sa.Text(),
            nullable=True,
            server_default=sa.text("'openid email profile'"),
        ),
    )


def downgrade() -> None:
    op.drop_column("tenant_config", "oidc_scopes")
    op.drop_column("tenant_config", "oidc_client_id")
    op.drop_column("tenant_config", "oidc_issuer")
