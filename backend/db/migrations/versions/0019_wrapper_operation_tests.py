"""Add api_wrapper_operation_tests table and tenant_config.test_staleness_days."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "api_wrapper_operation_tests",
        sa.Column(
            "id",
            UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "wrapper_id",
            UUID(as_uuid=True),
            sa.ForeignKey("api_wrappers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("operation_name", sa.Text, nullable=False),
        sa.Column(
            "tested_by_user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id"),
            nullable=False,
        ),
        sa.Column(
            "tested_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("latency_ms", sa.Integer, nullable=True),
        sa.Column("response_summary", JSONB, nullable=True),
        sa.Column("error_message", sa.Text, nullable=True),
        sa.CheckConstraint("status IN ('success', 'failed')", name="ck_test_status"),
    )
    op.create_index(
        "ix_api_wrapper_op_tests_wrapper_op_time",
        "api_wrapper_operation_tests",
        ["wrapper_id", "operation_name", sa.text("tested_at DESC")],
    )
    op.add_column(
        "tenant_config",
        sa.Column("test_staleness_days", sa.Integer, nullable=False, server_default="14"),
    )


def downgrade() -> None:
    op.drop_column("tenant_config", "test_staleness_days")
    op.drop_index("ix_api_wrapper_op_tests_wrapper_op_time", "api_wrapper_operation_tests")
    op.drop_table("api_wrapper_operation_tests")
