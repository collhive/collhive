"""Add model_discovery_url to llm_providers."""

from alembic import op
import sqlalchemy as sa

revision = "0029"
down_revision = "0028"


def upgrade() -> None:
    op.add_column(
        "llm_providers",
        sa.Column("model_discovery_url", sa.Text, nullable=True),
    )


def downgrade() -> None:
    op.drop_column("llm_providers", "model_discovery_url")
