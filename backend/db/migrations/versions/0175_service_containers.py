"""Service containers, the warm container's lease, the service_call trace row.

Revision ID: 0175
Revises: 0174
Create Date: 2026-10-30

the backend call path of services:

- ``services.idle_timeout_seconds`` (INTEGER NOT NULL DEFAULT 900, CHECK 60..86400)
  and ``services.max_lifetime_seconds`` (INTEGER NOT NULL DEFAULT 7200, CHECK
  300..86400), with ``idle_timeout_seconds <= max_lifetime_seconds`` (CHECK):
  the warm container's lease, per service (decision 2026-10-29: 15 minutes idle).
- ``service_containers`` - one row per warm container (``ON DELETE CASCADE`` from
  ``services``): ``revision_id`` (``ON DELETE SET NULL``), ``image_hash``,
  ``source_hash``, ``config_hash`` (the settings fixed when the sandbox is created:
  the network allowlist and the concurrent-call cap), ``sandbox_id``, ``status``
  (starting | running | ended), ``ended_reason``, ``started_at``, ``last_used_at``,
  ``ended_at``, ``sandbox_released_at`` (set when the runner no longer has the
  sandbox of a row ended ``replaced``, which keeps counting toward the global
  ceiling until then). At most one live row per (service, revision): the partial
  unique index that resolves racing starts.
- ``ck_audit_trace_events_event_type`` gains ``service_call``.

Downgrade: drops the table and the columns; restores the trace CHECK ``NOT VALID``
(``audit_trace_events`` is append-only - the 0153 / 0155 / 0165 / 0168 / 0172
precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0175"
down_revision = "0174"
branch_labels = None
depends_on = None

_SERVICES = "services"
_CONTAINERS = "service_containers"
_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

_IDLE_DEFAULT, _IDLE_MIN, _IDLE_MAX = 900, 60, 86400
_LIFETIME_DEFAULT, _LIFETIME_MIN, _LIFETIME_MAX = 7200, 300, 86400

# Frozen as literals (0173's set; 0174 does not change it), never imported from ``TraceEventType``.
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
    "environment_session_started",
    "environment_session_ended",
    "environment_session_refused",
    "llm_refused",
    "environment_file_in",
    "environment_file_out",
    "answer_cut_off",
    "answer_continued",
    "turn_resumed",
    "turn_stopped",
    "turn_paused",
    "history_fit",
    "user_choice",
    "conversation_summarised",
    "conversation_summary_failed",
    "tool_result_compacted",
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("service_call",)

_STATUSES = ("starting", "running", "ended")
_END_REASONS = (
    "idle",
    "lifetime",
    "gone",
    "start_failed",
    "force_stopped",
    "replaced",
    "service_deleted",
    "admin_stopped",
)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.add_column(
        _SERVICES,
        sa.Column(
            "idle_timeout_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_IDLE_DEFAULT)),
        ),
    )
    op.add_column(
        _SERVICES,
        sa.Column(
            "max_lifetime_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_LIFETIME_DEFAULT)),
        ),
    )
    op.create_check_constraint(
        "ck_services_idle_timeout",
        _SERVICES,
        f"idle_timeout_seconds BETWEEN {_IDLE_MIN} AND {_IDLE_MAX}",
    )
    op.create_check_constraint(
        "ck_services_max_lifetime",
        _SERVICES,
        f"max_lifetime_seconds BETWEEN {_LIFETIME_MIN} AND {_LIFETIME_MAX}",
    )
    op.create_check_constraint(
        "ck_services_idle_within_lifetime",
        _SERVICES,
        "idle_timeout_seconds <= max_lifetime_seconds",
    )

    op.create_table(
        _CONTAINERS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "service_id",
            UUID(as_uuid=True),
            sa.ForeignKey("services.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "revision_id",
            UUID(as_uuid=True),
            sa.ForeignKey("service_revisions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("image_hash", sa.Text(), nullable=False),
        sa.Column("source_hash", sa.Text(), nullable=False),
        sa.Column("config_hash", sa.Text(), nullable=False),
        sa.Column("sandbox_id", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default="starting"),
        sa.Column("ended_reason", sa.Text(), nullable=True),
        sa.Column(
            "started_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.Column(
            "last_used_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.Column("ended_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("sandbox_released_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.CheckConstraint(_in_expr("status", _STATUSES), name="ck_service_containers_status"),
        sa.CheckConstraint(
            f"ended_reason IS NULL OR {_in_expr('ended_reason', _END_REASONS)}",
            name="ck_service_containers_ended_reason",
        ),
        sa.CheckConstraint(
            "(status = 'ended') = (ended_at IS NOT NULL) "
            "AND (status = 'ended') = (ended_reason IS NOT NULL)",
            name="ck_service_containers_ended",
        ),
        sa.CheckConstraint(
            "status <> 'running' OR sandbox_id IS NOT NULL",
            name="ck_service_containers_running_sandbox",
        ),
        sa.CheckConstraint(
            "image_hash ~ '^[a-f0-9]{64}$' AND source_hash ~ '^[a-f0-9]{64}$' "
            "AND config_hash ~ '^[a-f0-9]{64}$'",
            name="ck_service_containers_hashes",
        ),
        sa.CheckConstraint(
            "sandbox_released_at IS NULL OR status = 'ended'",
            name="ck_service_containers_released",
        ),
    )
    op.create_index(
        "uq_service_containers_live",
        _CONTAINERS,
        ["service_id", "revision_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'ended'"),
    )
    op.create_index(
        "ix_service_containers_live",
        _CONTAINERS,
        ["status"],
        postgresql_where=sa.text("status <> 'ended'"),
    )

    op.create_index(
        "ix_service_containers_unreleased",
        _CONTAINERS,
        ["service_id"],
        postgresql_where=sa.text(
            "status = 'ended' AND ended_reason = 'replaced' AND sandbox_released_at IS NULL"
        ),
    )

    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_NEW_VALUES)})"
    )


def downgrade() -> None:
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_OLD_VALUES)}) NOT VALID"
    )
    op.drop_index("ix_service_containers_unreleased", table_name=_CONTAINERS)
    op.drop_index("ix_service_containers_live", table_name=_CONTAINERS)
    op.drop_index("uq_service_containers_live", table_name=_CONTAINERS)
    op.drop_table(_CONTAINERS)
    op.drop_constraint("ck_services_idle_within_lifetime", _SERVICES, type_="check")
    op.drop_constraint("ck_services_max_lifetime", _SERVICES, type_="check")
    op.drop_constraint("ck_services_idle_timeout", _SERVICES, type_="check")
    op.drop_column(_SERVICES, "max_lifetime_seconds")
    op.drop_column(_SERVICES, "idle_timeout_seconds")
