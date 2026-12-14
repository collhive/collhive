"""Drop FK from messages.audit_event_id.

write_audit_event() is fire-and-forget (asyncio.create_task) — the audit_events
row may not exist yet when the assistant message is inserted. Store the UUID as a
plain label; no referential integrity needed for the join query.
"""

from alembic import op

revision = "0028"
down_revision = "0027"


def upgrade() -> None:
    op.drop_constraint("messages_audit_event_id_fkey", "messages", type_="foreignkey")


def downgrade() -> None:
    op.create_foreign_key(
        "messages_audit_event_id_fkey",
        "messages",
        "audit_events",
        ["audit_event_id"],
        ["id"],
        ondelete="SET NULL",
    )
