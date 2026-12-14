"""Add audit_tool_call_steps child table (multi-step subagent execution).

Revision ID: 0059
Revises: 0058
Create Date: 2026-07-13

Changes:
  Creates ``audit_tool_call_steps`` — one row per individual tool call within a
  turn (``1 audit_tool_calls : N audit_tool_call_steps``). The parent
  ``audit_tool_calls`` row stays one per turn (turn-level status/latency/
  token_usage/conversation_id); once the multi-step loop lands, each call
  the Subagent makes within that turn is recorded here.

  Columns:
    id                   UUID PK
    audit_tool_call_id   UUID NOT NULL — soft link to audit_tool_calls.id, indexed,
                         deliberately NOT a DB foreign key (see below)
    position             INTEGER NOT NULL — 0-based order within the turn
    skill_name           TEXT NOT NULL
    skill_group          TEXT NOT NULL
    mcp_server           TEXT NOT NULL
    mcp_tool             TEXT NOT NULL
    arguments            JSONB NULLABLE — sanitized args for this call only
    dispatch_via         TEXT NULLABLE — mirrors audit_tool_calls.dispatch_via
    status               TEXT NOT NULL — success | rbac_denied | autonomy_denied | error
    response_summary     TEXT NOT NULL
    latency_ms           INTEGER NOT NULL — duration of this individual call
    timestamp            TIMESTAMPTZ NOT NULL default now()

  Constraints:
    UNIQUE (audit_tool_call_id, position) — a turn cannot record two calls at
    the same position.
    CHECK on status, closed set per AuditStepStatus in db/constants.py. This is
    a distinct set from AuditStatus (audit_tool_calls.status): steps add
    'autonomy_denied' and drop the turn-level 'clarification_requested' /
    'policy_blocked' outcomes, which by definition never reach a tool call.

  Index on audit_tool_call_id for the parent-turn lookup.

Write ordering — why there is NO foreign key on audit_tool_call_id:
  Step rows are written DURING the turn (one per tool call, as it happens), but
  the parent ``audit_tool_calls`` row is not written until the turn's ``finally``
  block, at the END. A real FK would fire on the very first step insert, before
  its parent row exists.

  This is settled precedent: ``audit_trace_events.audit_event_id`` carries no DB
  FK for exactly this reason, and migration 0005 exists solely to DROP the FK it
  originally had. ``audit_tool_call_steps`` follows the same rule — referential
  integrity is maintained in application code, which is appropriate for an
  append-only audit log.

  The trade-off is deliberate: an orphan step row beats a missing one. Writing
  steps immediately means a turn that crashes mid-loop still leaves a durable
  record of the tool calls that actually executed (including a mutating one).
  Deferring the writes until the parent committed — which an FK would force —
  would mean a crashed turn records nothing, precisely the audit gap this table
  exists to close. Losing ON DELETE CASCADE costs little: the governance domain
  is append-only and audit rows are never deleted (deleting a conversation sets
  ``audit_tool_calls.conversation_id`` to NULL rather than removing the row).

  This is schema + telemetry-writer plumbing only. Nothing writes to this
  table yet — the multi-step loop that populates it is not built here.

Reversible: downgrade drops the table (index and CHECK/UNIQUE constraints go
with it).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None

_TABLE = "audit_tool_call_steps"
_STATUS_CHECK = "ck_audit_tool_call_steps_status"
_UNIQUE_CALL_POSITION = "uq_audit_tool_call_steps_call_position"
_IDX_NAME = "ix_audit_tool_call_steps_audit_tool_call_id"

# Closed set — must mirror AuditStepStatus in backend/db/constants.py.
_STATUS_VALUES = ("success", "rbac_denied", "autonomy_denied", "error")


def _in_expr(column: str, values: tuple) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        # Soft link — NOT a foreign key. See the module docstring / migration 0005.
        sa.Column("audit_tool_call_id", UUID(as_uuid=True), nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("skill_name", sa.Text, nullable=False),
        sa.Column("skill_group", sa.Text, nullable=False),
        sa.Column("mcp_server", sa.Text, nullable=False),
        sa.Column("mcp_tool", sa.Text, nullable=False),
        sa.Column("arguments", JSONB, nullable=True),
        sa.Column("dispatch_via", sa.Text, nullable=True),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("response_summary", sa.Text, nullable=False),
        sa.Column("latency_ms", sa.Integer, nullable=False),
        sa.Column(
            "timestamp",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("audit_tool_call_id", "position", name=_UNIQUE_CALL_POSITION),
        sa.CheckConstraint(_in_expr("status", _STATUS_VALUES), name=_STATUS_CHECK),
    )
    op.create_index(_IDX_NAME, _TABLE, ["audit_tool_call_id"])


def downgrade() -> None:
    op.drop_index(_IDX_NAME, table_name=_TABLE)
    op.drop_table(_TABLE)
