"""Exact sandbox activity attribution and the View page's indexes.

Revision ID: 0145
Revises: 0144
Create Date: 2026-10-21

- ``audit_tool_call_steps.environment_session_id``: nullable FK to
  ``environment_sessions`` (ON DELETE SET NULL), indexed. The environment
  dispatch sets it, so the View page's Activity is exact for new rows. Rows
  written before this migration keep NULL and stay on the time-window
  fallback.
- ``ix_audit_trace_events_env_file_session``: partial expression index on
  ``(payload->>'session_id')`` for the two file events, which the page reads
  by session id.
- ``ix_environment_sessions_ended_at``: partial index for "Recently ended".

Plain ``CREATE INDEX`` (no precedent for CONCURRENTLY in this repo's
migrations, and the migration runs in one transaction); the trace index is
partial and only the two environment event types are indexed, so its build
touches few rows' worth of index entries.

Downgrade drops the three objects.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0145"
down_revision = "0144"
branch_labels = None
depends_on = None

_FK = "fk_audit_tool_call_steps_environment_session_id"


def upgrade() -> None:
    op.add_column(
        "audit_tool_call_steps",
        sa.Column("environment_session_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        _FK,
        "audit_tool_call_steps",
        "environment_sessions",
        ["environment_session_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_audit_tool_call_steps_environment_session_id",
        "audit_tool_call_steps",
        ["environment_session_id"],
    )
    op.create_index(
        "ix_audit_trace_events_env_file_session",
        "audit_trace_events",
        [sa.text("(payload->>'session_id')")],
        postgresql_where=sa.text("event_type IN ('environment_file_in', 'environment_file_out')"),
    )
    op.create_index(
        "ix_environment_sessions_ended_at",
        "environment_sessions",
        ["ended_at"],
        postgresql_where=sa.text("status = 'ended'"),
    )


def downgrade() -> None:
    op.drop_index("ix_environment_sessions_ended_at", table_name="environment_sessions")
    op.drop_index("ix_audit_trace_events_env_file_session", table_name="audit_trace_events")
    op.drop_index(
        "ix_audit_tool_call_steps_environment_session_id", table_name="audit_tool_call_steps"
    )
    op.drop_constraint(_FK, "audit_tool_call_steps", type_="foreignkey")
    op.drop_column("audit_tool_call_steps", "environment_session_id")
