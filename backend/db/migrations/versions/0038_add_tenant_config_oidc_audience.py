"""Add oidc_audience column to tenant_config.

tenant_config becomes the single source of OIDC configuration for both the
web-chat PKCE flow and the Bearer-JWT validation path.  oidc_audience holds
the access-token audience when it differs from oidc_client_id; NULL means
"fall back to client_id" (OIDC default for single-audience deployments).

Revision ID: 0038
Revises: 0037
Create Date: 2026-06-10

"""

import sqlalchemy as sa
from alembic import op

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenant_config",
        sa.Column("oidc_audience", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("tenant_config", "oidc_audience")
