"""Execution-environment sessions in chat.

Revision ID: 0135
Revises: 0134
Create Date: 2026-10-14

- ``environment_sessions``: one row per session — the sandbox one owner
  uses for one environment. ``environment_id`` (FK
  ``execution_environments`` CASCADE), exactly one of ``conversation_id``
  (FK ``conversations`` CASCADE) and ``automation_run_id`` (FK
  ``automation_runs`` CASCADE) (a CHECK), ``user_id`` (FK ``users``
  CASCADE), ``sandbox_id`` (NULL until started), ``definition_hash`` (the
  image hash started from), ``status`` (``starting | running | ended``),
  ``ended_reason`` (``session_end | idle | lifetime | force_stopped |
  conversation_deleted | run_finished | start_failed | gone |
  environment_deleted``), ``started_at`` / ``last_used_at`` /
  ``ended_at``. One live session per (environment, conversation) and per
  (environment, automation run): two partial unique indexes ``WHERE status
  <> 'ended'``.
- ``system_config.environment_max_sandboxes_total`` (default 20, CHECK
  1..1000): the global ceiling on live sessions, admin-editable (decision
  2026-10-14).
- ``system_config.install_id`` (UUID, NOT NULL, ``gen_random_uuid()``,
  generated once — the existing row gets one here): this installation's
  id, carried in every sandbox's session-id label so the
  session reconcile deletes only this install's orphans on a Docker daemon
  shared with another install.
- ``ck_audit_trace_events_event_type`` gains ``environment_session_started``,
  ``environment_session_ended`` and ``environment_session_refused``.

Downgrade drops the table and the column; existing session trace rows
survive (the old CHECK comes back NOT VALID, the 0128 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0135"
down_revision = "0134"
branch_labels = None
depends_on = None

_SESSIONS = "environment_sessions"
# Frozen as literals: a migration states the schema as it was decided.
_STATUSES = ("starting", "running", "ended")
_END_REASONS = (
    "session_end",
    "idle",
    "lifetime",
    "force_stopped",
    "conversation_deleted",
    "run_finished",
    "start_failed",
    "gone",
    "environment_deleted",
)
_CONFIG = "system_config"
_CEILING_COLUMN = "environment_max_sandboxes_total"
_INSTALL_COLUMN = "install_id"
_CEILING_CONSTRAINT = "ck_system_config_environment_max_sandboxes_total"
_CEILING_DEFAULT = 20
_CEILING_MIN = 1
_CEILING_MAX = 1000

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"
# The 0129 set (0130-0134 did not change it).
_TRACE_OLD_VALUES = (
    "group_routed",
    "clarification_requested",
    "rbac_check",
    "rbac_denied",
    "skill_selected",
    "identity_proxied",
    "tool_called",
    "tool_result",
    "response_synthesized",
    "error",
    "direct_answer",
    "llm_retrying",
    "llm_fallback",
    "llm_request_payload",
    "llm_response_payload",
    "output_validation_retry",
    "policy_blocked",
    "autonomy_denied",
    "step_limit_reached",
    "admin_confirm",
    "undeclared_tool_denied",
    "skill_unavailable",
    "persona_consulted",
    "tool_selected",
    "tool_call_deduplicated",
    "turn_error",
    "llm_stream_regenerated",
    "llm_fallback_skipped",
    "llm_step_models",
    "tool_limit_paused",
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + (
    "environment_session_started",
    "environment_session_ended",
    "environment_session_refused",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(f'{v!r}' for v in values)})"


def _clock(name: str) -> sa.Column:
    return sa.Column(
        name,
        sa.TIMESTAMP(timezone=True),
        nullable=False,
        server_default=sa.text("clock_timestamp()"),
    )


def upgrade() -> None:
    op.create_table(
        _SESSIONS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "environment_id",
            UUID(as_uuid=True),
            sa.ForeignKey("execution_environments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "conversation_id",
            UUID(as_uuid=True),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "automation_run_id",
            UUID(as_uuid=True),
            sa.ForeignKey("automation_runs.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("sandbox_id", sa.Text(), nullable=True),
        sa.Column("definition_hash", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="starting"),
        sa.Column("ended_reason", sa.Text(), nullable=True),
        _clock("started_at"),
        _clock("last_used_at"),
        sa.Column("ended_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.CheckConstraint(_in("status", _STATUSES), name="ck_environment_sessions_status"),
        sa.CheckConstraint(
            f"ended_reason IS NULL OR {_in('ended_reason', _END_REASONS)}",
            name="ck_environment_sessions_ended_reason",
        ),
        sa.CheckConstraint(
            "(conversation_id IS NULL) <> (automation_run_id IS NULL)",
            name="ck_environment_sessions_one_owner",
        ),
        sa.CheckConstraint(
            "(status = 'ended') = (ended_at IS NOT NULL) "
            "AND (status = 'ended') = (ended_reason IS NOT NULL)",
            name="ck_environment_sessions_ended",
        ),
        sa.CheckConstraint(
            "status <> 'running' OR sandbox_id IS NOT NULL",
            name="ck_environment_sessions_running_sandbox",
        ),
    )
    op.create_index(
        "uq_environment_sessions_live_conversation",
        _SESSIONS,
        ["environment_id", "conversation_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'ended' AND conversation_id IS NOT NULL"),
    )
    op.create_index(
        "uq_environment_sessions_live_run",
        _SESSIONS,
        ["environment_id", "automation_run_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'ended' AND automation_run_id IS NOT NULL"),
    )
    op.create_index(
        "ix_environment_sessions_live",
        _SESSIONS,
        ["environment_id"],
        postgresql_where=sa.text("status <> 'ended'"),
    )
    op.create_index("ix_environment_sessions_conversation", _SESSIONS, ["conversation_id"])
    op.create_index("ix_environment_sessions_run", _SESSIONS, ["automation_run_id"])

    op.add_column(
        _CONFIG,
        sa.Column(
            _CEILING_COLUMN,
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_CEILING_DEFAULT)),
        ),
    )
    op.create_check_constraint(
        _CEILING_CONSTRAINT,
        _CONFIG,
        f"{_CEILING_COLUMN} BETWEEN {_CEILING_MIN} AND {_CEILING_MAX}",
    )

    op.add_column(
        _CONFIG,
        sa.Column(
            _INSTALL_COLUMN,
            UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
    )

    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in('event_type', _TRACE_NEW_VALUES)})"
    )


def downgrade() -> None:
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in('event_type', _TRACE_OLD_VALUES)}) NOT VALID"
    )
    op.drop_column(_CONFIG, _INSTALL_COLUMN)
    op.drop_constraint(_CEILING_CONSTRAINT, _CONFIG, type_="check")
    op.drop_column(_CONFIG, _CEILING_COLUMN)
    op.drop_table(_SESSIONS)
