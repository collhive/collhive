"""Add OAuth and static auth columns to mcp_servers

Revision ID: 0011
Revises: 0010
Create Date: 2026-05-19
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("mcp_servers", sa.Column("oauth_client_id", sa.Text(), nullable=True))
    op.add_column("mcp_servers", sa.Column("oauth_client_secret", sa.LargeBinary(), nullable=True))
    op.add_column("mcp_servers", sa.Column("static_api_key", sa.LargeBinary(), nullable=True))
    op.add_column("mcp_servers", sa.Column("oauth_authorize_url", sa.Text(), nullable=True))
    op.add_column("mcp_servers", sa.Column("oauth_token_url", sa.Text(), nullable=True))
    op.add_column(
        "mcp_servers",
        sa.Column("oauth_scopes", postgresql.ARRAY(sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("mcp_servers", "oauth_scopes")
    op.drop_column("mcp_servers", "oauth_token_url")
    op.drop_column("mcp_servers", "oauth_authorize_url")
    op.drop_column("mcp_servers", "static_api_key")
    op.drop_column("mcp_servers", "oauth_client_secret")
    op.drop_column("mcp_servers", "oauth_client_id")
