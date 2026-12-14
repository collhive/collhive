"""Rolling conversation summary: columns, the setting, the trace rows.

Revision ID: 0172
Revises: 0171
Create Date: 2026-10-29

Decisions 2026-10-29: when a model call cannot carry every message of the
history, the messages it leaves out are summarised into a rolling summary kept
with the conversation, and the summary is sent in their place.

* ``conversations.rolling_summary`` (BYTEA, nullable): the summary, encrypted with
  the owner's key like ``messages.content``. NULL: no summary yet.
* ``conversations.summary_through_sequence`` (INTEGER, nullable): the cursor, the
  last message sequence the summary covers. Moved only by a compare-and-set, so a
  stale update never overwrites a newer one. NULL exactly when the summary is
  (``ck_conversations_summary_pair``).
* ``conversations.summary_marker_sequence`` (INTEGER, nullable): the sequence of
  the prompt of the turn that first summarised - where the thread shows its
  "Earlier messages were summarised" line. Set once.
* ``conversations.summary_updated_at`` (TIMESTAMPTZ, nullable): when the summary
  last changed (a client re-reads a summary it showed earlier).
* ``admin_chat_conversations.rolling_summary`` / ``summary_through_sequence``: the
  same, for the Admin Assistant's single conversation.
* ``system_config.summarise_older_messages`` BOOLEAN NOT NULL DEFAULT true: the
  switch, on for new and existing installs.
* ``system_config.summary_max_tokens`` INTEGER NOT NULL DEFAULT 2000 (CHECK > 0):
  the cap on the summary's size.
* ``ck_system_model_entries_setting`` gains ``summary`` (the "Conversation summary"
  model list).
* ``ck_audit_trace_events_event_type`` gains ``conversation_summarised`` and
  ``conversation_summary_failed``.

Downgrade: drops the columns (summaries go with them), removes the ``summary``
model list, and restores the trace CHECK ``NOT VALID`` (``audit_trace_events`` is
append-only - the 0153 / 0155 / 0165 / 0168 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0172"
down_revision = "0171"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"
_SETTING_CK = "ck_system_model_entries_setting"
_PAIR_CK = "ck_conversations_summary_pair"
_ADMIN_PAIR_CK = "ck_admin_chat_conversations_summary_pair"
_CAP_CK = "ck_system_config_summary_max_tokens"

# Frozen as literals (0168's set; 0169-0171 change neither this CHECK nor the
# setting one), never imported from ``TraceEventType``.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + (
    "conversation_summarised",
    "conversation_summary_failed",
)

_SETTINGS_OLD = ("supervisor", "admin_agent", "title_generator", "guard")
_SETTINGS_NEW = _SETTINGS_OLD + ("summary",)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.add_column("conversations", sa.Column("rolling_summary", sa.LargeBinary(), nullable=True))
    op.add_column(
        "conversations", sa.Column("summary_through_sequence", sa.Integer(), nullable=True)
    )
    op.add_column(
        "conversations", sa.Column("summary_marker_sequence", sa.Integer(), nullable=True)
    )
    op.add_column(
        "conversations", sa.Column("summary_updated_at", sa.TIMESTAMP(timezone=True), nullable=True)
    )
    op.create_check_constraint(
        _PAIR_CK,
        "conversations",
        "(rolling_summary IS NULL) = (summary_through_sequence IS NULL)",
    )
    op.add_column(
        "admin_chat_conversations", sa.Column("rolling_summary", sa.LargeBinary(), nullable=True)
    )
    op.add_column(
        "admin_chat_conversations",
        sa.Column("summary_through_sequence", sa.Integer(), nullable=True),
    )
    op.create_check_constraint(
        _ADMIN_PAIR_CK,
        "admin_chat_conversations",
        "(rolling_summary IS NULL) = (summary_through_sequence IS NULL)",
    )
    op.add_column(
        "system_config",
        sa.Column(
            "summarise_older_messages",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "system_config",
        sa.Column("summary_max_tokens", sa.Integer(), nullable=False, server_default="2000"),
    )
    op.create_check_constraint(_CAP_CK, "system_config", "summary_max_tokens > 0")
    op.drop_constraint(_SETTING_CK, "system_model_entries", type_="check")
    op.create_check_constraint(
        _SETTING_CK, "system_model_entries", _in_expr("setting", _SETTINGS_NEW)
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
    op.execute("DELETE FROM system_model_entries WHERE setting = 'summary'")
    op.drop_constraint(_SETTING_CK, "system_model_entries", type_="check")
    op.create_check_constraint(
        _SETTING_CK, "system_model_entries", _in_expr("setting", _SETTINGS_OLD)
    )
    op.drop_constraint(_CAP_CK, "system_config", type_="check")
    op.drop_column("system_config", "summary_max_tokens")
    op.drop_column("system_config", "summarise_older_messages")
    op.drop_constraint(_ADMIN_PAIR_CK, "admin_chat_conversations", type_="check")
    op.drop_column("admin_chat_conversations", "summary_through_sequence")
    op.drop_column("admin_chat_conversations", "rolling_summary")
    op.drop_constraint(_PAIR_CK, "conversations", type_="check")
    op.drop_column("conversations", "summary_updated_at")
    op.drop_column("conversations", "summary_marker_sequence")
    op.drop_column("conversations", "summary_through_sequence")
    op.drop_column("conversations", "rolling_summary")
