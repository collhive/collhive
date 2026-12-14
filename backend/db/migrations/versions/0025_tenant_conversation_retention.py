import sqlalchemy as sa
from alembic import op

revision = "0025"
down_revision = "0024"


def upgrade() -> None:
    op.add_column(
        "tenant_config",
        sa.Column("conversation_retention_days", sa.Integer, nullable=True),
    )


def downgrade() -> None:
    op.drop_column("tenant_config", "conversation_retention_days")
