import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0027"
down_revision = "0026"


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column(
            "audit_event_id",
            UUID(as_uuid=True),
            sa.ForeignKey("audit_events.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("ix_messages_audit_event_id", "messages", ["audit_event_id"])


def downgrade() -> None:
    op.drop_index("ix_messages_audit_event_id", table_name="messages")
    op.drop_column("messages", "audit_event_id")
