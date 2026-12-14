import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0026"
down_revision = "0025"


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("pending_clarification", JSONB, nullable=True),
    )


def downgrade() -> None:
    op.drop_column("conversations", "pending_clarification")
