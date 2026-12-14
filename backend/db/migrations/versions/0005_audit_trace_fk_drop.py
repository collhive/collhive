"""Drop FK on agent_trace_events.audit_event_id

The audit_events row is written once at turn completion (after all trace events
are already scheduled). Without this change the FK fires on the first trace
event insert, before the audit row exists. Logical integrity is maintained
by application code; DB-level FK enforcement is not needed for an append-only
audit log.

Revision ID: 0005
Revises: 0004
Create Date: 2026-04-27

"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(
        "agent_trace_events_audit_event_id_fkey",
        "agent_trace_events",
        type_="foreignkey",
    )


def downgrade() -> None:
    op.create_foreign_key(
        "agent_trace_events_audit_event_id_fkey",
        "agent_trace_events",
        "audit_events",
        ["audit_event_id"],
        ["id"],
    )
