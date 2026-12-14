"""The ``ask_user`` built-in tool: paused questions, their record, the CHECKs.

Revision ID: 0168
Revises: 0167
Create Date: 2026-10-29

Decisions 2026-10-29: the model asks the employee to choose between
options mid-turn; the turn pauses (reusing paused turns) until they
answer, skip, or 24 hours pass.

* ``messages.turn_paused_at`` (TIMESTAMPTZ, nullable): when a turn paused, on its
  prompt - what the 24 hour expiry of a ``user_choice`` pause counts from. Set
  by ``pause_turn_attempt``, cleared when the pause is answered, stopped or
  expires. NULL for a prompt that is not paused.
* ``messages.user_choices`` (BYTEA, nullable): the questions asked during an
  answer's turn and what the employee chose, encrypted with their key like
  ``messages.content``. NULL for almost every message.
* ``ck_messages_turn_wait_reason`` gains ``user_choice``.
* ``ck_audit_trace_events_event_type`` gains ``user_choice`` (the question, the
  options and the answer, written by the attempt that resumes the turn).
* ``ck_builtin_tool_settings_tool`` gains ``ask_user`` (the enum's mirror; the
  tool has no settings, so no row is written for it).
* No ``persona_servers`` row is touched: a ``builtin`` attachment stores an
  explicit tool list (0143), so no existing persona is granted the new tool; as
  a belt, a stray NULL ``tool_names`` of the built-in server (which would follow
  the manifest and so grant it) becomes the explicit list from before this migration.

Downgrade: drops the columns (the stored records go with them); a paused turn
waiting on a question ends (the 0155 precedent) and the trace CHECK is restored
``NOT VALID`` (``audit_trace_events`` is append-only - the 0153 / 0155 / 0165
precedent). It refuses while a persona attachment, security-profile entry or
skill tool names ``ask_user``, which would keep an unresolvable entry.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0168"
down_revision = "0167"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"
_WAIT_CK = "ck_messages_turn_wait_reason"
_TOOL_CHECK = "ck_builtin_tool_settings_tool"

# Frozen as literals (0165's set), never imported from ``TraceEventType``.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("user_choice",)

_WAIT_OLD = ("tool_limit", "desktop")
_WAIT_NEW = _WAIT_OLD + ("user_choice",)

_TOOLS_OLD = (
    "download_file",
    "list_my_skills",
    "read_my_skill",
    "create_my_skill",
    "update_my_skill",
    "delete_my_skill",
    "suggest_next_prompt",
    "save_helper",
    "delete_helper",
)
_TOOLS_NEW = _TOOLS_OLD + ("ask_user",)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.add_column("messages", sa.Column("turn_paused_at", sa.TIMESTAMP(timezone=True)))
    op.add_column("messages", sa.Column("user_choices", sa.LargeBinary(), nullable=True))
    # Turns already paused (tool limit / desktop) get the migration time, so a
    # row is never paused without a stamp; only `user_choice` pauses expire.
    op.execute("UPDATE messages SET turn_paused_at = now() WHERE turn_status = 'paused'")
    op.drop_constraint(_WAIT_CK, "messages", type_="check")
    op.create_check_constraint(
        _WAIT_CK,
        "messages",
        f"turn_wait_reason IS NULL OR {_in_expr('turn_wait_reason', _WAIT_NEW)}",
    )
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_NEW_VALUES)})"
    )
    op.drop_constraint(_TOOL_CHECK, "builtin_tool_settings", type_="check")
    op.create_check_constraint(_TOOL_CHECK, "builtin_tool_settings", _in_expr("tool", _TOOLS_NEW))
    old_array = ", ".join(f"'{v}'" for v in _TOOLS_OLD)
    op.execute(
        f"UPDATE persona_servers SET tool_names = ARRAY[{old_array}]::text[] "
        "WHERE tool_names IS NULL AND mcp_server_id IN "
        "(SELECT id FROM mcp_servers WHERE kind = 'builtin')"
    )


def downgrade() -> None:
    bind = op.get_bind()
    named = bind.execute(
        sa.text(
            "SELECT (SELECT count(*) FROM persona_servers ps JOIN mcp_servers s "
            "ON s.id = ps.mcp_server_id WHERE s.kind = 'builtin' "
            "AND 'ask_user' = ANY(ps.tool_names)) "
            "+ (SELECT count(*) FROM security_profile_tools p JOIN mcp_servers s "
            "ON s.id = p.mcp_server_id WHERE s.kind = 'builtin' "
            "AND p.mcp_tool = 'ask_user') "
            "+ (SELECT count(*) FROM skill_tools t JOIN mcp_servers s "
            "ON s.id = t.mcp_server_id WHERE s.kind = 'builtin' "
            "AND t.mcp_tool = 'ask_user')"
        )
    ).scalar_one()
    if named:
        raise RuntimeError(
            f"Refusing to downgrade 0168: {named} persona attachment(s), security profile "
            "entr(ies) or skill tool declaration(s) name ask_user. Remove them first."
        )
    op.drop_constraint(_TOOL_CHECK, "builtin_tool_settings", type_="check")
    op.create_check_constraint(_TOOL_CHECK, "builtin_tool_settings", _in_expr("tool", _TOOLS_OLD))
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_OLD_VALUES)}) NOT VALID"
    )
    op.execute(
        "UPDATE messages SET turn_status = 'ended', turn_wait_reason = NULL, "
        "heartbeat_ended = TRUE WHERE turn_wait_reason = 'user_choice'"
    )
    op.drop_constraint(_WAIT_CK, "messages", type_="check")
    op.create_check_constraint(
        _WAIT_CK,
        "messages",
        f"turn_wait_reason IS NULL OR {_in_expr('turn_wait_reason', _WAIT_OLD)}",
    )
    op.drop_column("messages", "user_choices")
    op.drop_column("messages", "turn_paused_at")
