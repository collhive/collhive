"""Add conversations.title and system_config.title_generator_model_id."""

from alembic import op
import sqlalchemy as sa

revision = "0030"
down_revision = "0029"


def upgrade() -> None:
    op.add_column("conversations", sa.Column("title", sa.LargeBinary, nullable=True))
    op.add_column(
        "system_config",
        sa.Column(
            "title_generator_model_id",
            sa.UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("system_config", "title_generator_model_id")
    op.drop_column("conversations", "title")
