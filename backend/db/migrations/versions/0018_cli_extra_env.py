"""Add cli_extra_env JSONB column to api_wrappers."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "api_wrappers",
        sa.Column(
            "cli_extra_env",
            JSONB,
            nullable=True,
            server_default="{}",
        ),
    )


def downgrade() -> None:
    op.drop_column("api_wrappers", "cli_extra_env")
