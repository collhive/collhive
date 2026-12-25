"""Live view settings: which tools of a service or an environment stream, and the limits.

Revision ID: 0214
Revises: 0213
Create Date: 2026-12-25

A tool call may show the employee what it is doing while it runs (JPEG frames and status lines).
This migration is the settings layer only; nothing here streams yet.

Services:
- ``service_tool_settings.live_view`` BOOLEAN NULL: the admin's live switch for one tool (NULL =
  follow the definition's ``stream.tools``, else off), kept by tool name across versions.
- ``services.stream`` / ``service_revisions.stream`` JSONB NULL: the definition's ``{tools, kinds}``
  - the DRAFT's and the one frozen on a revision when it is queued (it rides with the version, like
  the daemons; the build check reads the revision's).
- ``services.stream_max_fps`` / ``stream_max_frame_bytes`` (live limits, CHECKed) and
  ``stream_daemon_safe`` (the statement that no daemon produces what is streamed).

Environments:
- ``environment_tools.live_view`` BOOLEAN NOT NULL default false.
- ``execution_environments.stream_max_fps`` / ``stream_max_frame_bytes``.

The trace event types CHECK gains ``environment_live_view``. Bounds and defaults are frozen as literals, never imported from application code. Reversible: the
downgrade refuses while a live view is switched on or a version declares ``stream``.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0214"
down_revision = "0213"
branch_labels = None
depends_on = None

_FPS_MIN, _FPS_MAX, _FPS_DEFAULT = 1, 30, 10
_BYTES_MIN, _BYTES_MAX, _BYTES_DEFAULT = 16384, 2097152, 524288
_LIMIT_TABLES = ("services", "execution_environments")

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"
# The trace event types before this migration (frozen), and the one it adds: an environment's
# declared tool streamed a live view (counts only).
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
    "service_call",
    "tool_confirm",
    "tool_ask_granted",
    "tool_ask_revoked",
    "automation_renamed",
)
_TRACE_NEW_VALUES = (*_TRACE_OLD_VALUES, "environment_live_view")


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_NEW_VALUES)})"
    )
    op.add_column("service_tool_settings", sa.Column("live_view", sa.Boolean(), nullable=True))
    op.add_column("services", sa.Column("stream", JSONB(none_as_null=True), nullable=True))
    op.add_column("service_revisions", sa.Column("stream", JSONB(none_as_null=True), nullable=True))
    op.add_column(
        "services",
        sa.Column("stream_daemon_safe", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "environment_tools",
        sa.Column("live_view", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    for table in _LIMIT_TABLES:
        op.add_column(
            table,
            sa.Column(
                "stream_max_fps",
                sa.SmallInteger(),
                nullable=False,
                server_default=sa.text(str(_FPS_DEFAULT)),
            ),
        )
        op.add_column(
            table,
            sa.Column(
                "stream_max_frame_bytes",
                sa.Integer(),
                nullable=False,
                server_default=sa.text(str(_BYTES_DEFAULT)),
            ),
        )
        op.create_check_constraint(
            f"ck_{table}_stream_max_fps",
            table,
            f"stream_max_fps BETWEEN {_FPS_MIN} AND {_FPS_MAX}",
        )
        op.create_check_constraint(
            f"ck_{table}_stream_max_frame_bytes",
            table,
            f"stream_max_frame_bytes BETWEEN {_BYTES_MIN} AND {_BYTES_MAX}",
        )
    for table in ("services", "service_revisions"):
        op.create_check_constraint(
            f"ck_{table}_stream",
            table,
            "stream IS NULL OR (jsonb_typeof(stream) = 'object' "
            "AND jsonb_typeof(stream -> 'tools') = 'array' "
            "AND jsonb_typeof(stream -> 'kinds') = 'array')",
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(
        sa.text(
            "SELECT 1 FROM audit_trace_events WHERE event_type = 'environment_live_view' LIMIT 1"
        )
    ).first():
        raise RuntimeError(
            "Cannot downgrade 0214 while audit_trace_events holds environment_live_view rows "
            "(the audit trail is append-only)."
        )
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_OLD_VALUES)})"
    )
    for table, column, test in (
        ("service_tool_settings", "live_view", "live_view IS NOT NULL"),
        ("services", "stream", "stream IS NOT NULL"),
        ("service_revisions", "stream", "stream IS NOT NULL"),
        ("environment_tools", "live_view", "live_view"),
    ):
        if bind.execute(sa.text(f"SELECT 1 FROM {table} WHERE {test} LIMIT 1")).first():
            raise RuntimeError(
                f"Cannot downgrade 0214 while {table}.{column} holds a live view setting: "
                "remove it first."
            )
    for table in ("services", "service_revisions"):
        op.drop_constraint(f"ck_{table}_stream", table, type_="check")
    for table in _LIMIT_TABLES:
        op.drop_constraint(f"ck_{table}_stream_max_frame_bytes", table, type_="check")
        op.drop_constraint(f"ck_{table}_stream_max_fps", table, type_="check")
        op.drop_column(table, "stream_max_frame_bytes")
        op.drop_column(table, "stream_max_fps")
    op.drop_column("environment_tools", "live_view")
    op.drop_column("services", "stream_daemon_safe")
    op.drop_column("service_revisions", "stream")
    op.drop_column("services", "stream")
    op.drop_column("service_tool_settings", "live_view")
