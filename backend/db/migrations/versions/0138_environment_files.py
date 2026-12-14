"""Files in and out of execution-environment sandboxes.

Revision ID: 0138
Revises: 0137
Create Date: 2026-10-14

- ``message_attachments.origin`` (``upload | sandbox_output``, NOT NULL,
  default ``upload``, CHECK): where a file came from. Every existing row is
  an ``upload`` (the employee's, or an image a tool returned). A
  ``sandbox_output`` is a file an execution environment's session delivered
  with a reply or a run's output; a conversation read lists it (and a
  sandbox-only upload) by metadata and the client fetches it through the
  download route, instead of inlining its bytes.
- Pending uploads (the HTTP upload route replaces a 256 MiB WebSocket frame):
  ``message_attachments.message_id`` becomes nullable and the table gains
  ``conversation_id`` (FK ``conversations`` CASCADE, NULL for an upload made
  before the conversation exists) and ``user_id`` (FK ``users`` CASCADE). A
  row with no message is a PENDING upload; CHECK ``message_id IS NOT NULL OR
  user_id IS NOT NULL``; a partial index on ``created_at WHERE message_id IS
  NULL`` serves the reaper; partial indexes on ``conversation_id`` and
  ``user_id`` (``WHERE ... IS NOT NULL``) serve the cascading deletes.
- ``environment_session_files``: which conversation attachments were copied
  into a session's ``/work/in`` (PK ``(session_id, attachment_id)``, both
  FKs CASCADE, ``path``, unique ``(session_id, path)``, an index on
  ``attachment_id``). Makes the copy-in
  idempotent per (session, attachment) and remembers the names in use so a
  second file of the same name is de-duplicated.
- ``ck_environment_tools_name`` reserves one more built-in name,
  ``import_attachment``. A declared tool already carrying that name (it
  would now shadow the built-in) is renamed first to the first free of
  ``declared_import_attachment``, ``declared_import_attachment_2``, ...; the
  persona attachments (``persona_servers.tool_names``), security-profile tool
  rules and skill tool rows that named it are rewritten to match.
- ``ck_audit_trace_events_event_type`` gains ``environment_file_in`` and
  ``environment_file_out``.

Downgrade drops the table and the column, restores the old name CHECK, and
restores the trace CHECK ``NOT VALID`` (``audit_trace_events`` is
append-only, so rows written under the new values survive: the 0115 /
0125 / 0128 / 0136 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0138"
down_revision = "0137"
branch_labels = None
depends_on = None

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Frozen as literals (the 0136 set), never imported from ``TraceEventType``.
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
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("environment_file_in", "environment_file_out")

_TOOLS = "environment_tools"
_TOOL_NAME_CONSTRAINT = "ck_environment_tools_name"
_TOOL_NAME_PATTERN = "[a-z][a-z0-9_]{0,63}"
_RESERVED_OLD = ("session_start", "session_end", "exec", "read_file", "write_file")
_RESERVED_NEW = _RESERVED_OLD + ("import_attachment",)

_ATTACHMENTS = "message_attachments"
_ORIGIN_CONSTRAINT = "ck_message_attachments_origin"
_ORIGINS = ("upload", "sandbox_output")

_FILES = "environment_session_files"
_PENDING_OWNER = "ck_message_attachments_pending_owner"


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def _tool_name_check(reserved: tuple[str, ...]) -> str:
    return f"name ~ '^{_TOOL_NAME_PATTERN}$' AND NOT ({_in_expr('name', reserved)})"


def _rename_shadowing_tools() -> None:
    """Rename each declared tool called ``import_attachment`` to the first free
    ``declared_import_attachment[_N]`` of its environment, and rewrite every
    place that named it: ``persona_servers.tool_names`` (the persona
    attachments of that environment server), ``security_profile_tools`` and
    ``skill_tools`` rows of that server. A name is free per environment (the
    unique ``(environment_id, name)`` index)."""
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(f"SELECT id, environment_id FROM {_TOOLS} WHERE name = 'import_attachment'")
    ).all()
    for tool_id, environment_id in rows:
        taken = set(
            conn.execute(
                sa.text(f"SELECT name FROM {_TOOLS} WHERE environment_id = :e"),
                {"e": environment_id},
            ).scalars()
        )
        new_name = "declared_import_attachment"
        counter = 2
        while new_name in taken:
            new_name = f"declared_import_attachment_{counter}"
            counter += 1
        conn.execute(
            sa.text(f"UPDATE {_TOOLS} SET name = :n WHERE id = :i"), {"n": new_name, "i": tool_id}
        )
        conn.execute(
            sa.text(
                "UPDATE persona_servers SET tool_names = array_replace("
                "tool_names, 'import_attachment', :n) "
                "WHERE mcp_server_id = :e AND 'import_attachment' = ANY(tool_names)"
            ),
            {"n": new_name, "e": environment_id},
        )
        conn.execute(
            sa.text(
                "UPDATE security_profile_tools SET mcp_tool = :n "
                "WHERE mcp_server_id = :e AND mcp_tool = 'import_attachment'"
            ),
            {"n": new_name, "e": environment_id},
        )
        conn.execute(
            sa.text(
                "UPDATE skill_tools SET mcp_tool = :n "
                "WHERE mcp_server_id = :e AND mcp_tool = 'import_attachment'"
            ),
            {"n": new_name, "e": environment_id},
        )


def upgrade() -> None:
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_NEW_VALUES)})"
    )

    op.add_column(
        _ATTACHMENTS,
        sa.Column("origin", sa.Text(), nullable=False, server_default="upload"),
    )
    op.create_check_constraint(_ORIGIN_CONSTRAINT, _ATTACHMENTS, _in_expr("origin", _ORIGINS))
    op.alter_column(_ATTACHMENTS, "message_id", existing_type=UUID(as_uuid=True), nullable=True)
    op.add_column(
        _ATTACHMENTS,
        sa.Column(
            "conversation_id",
            UUID(as_uuid=True),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.add_column(
        _ATTACHMENTS,
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        _PENDING_OWNER, _ATTACHMENTS, "message_id IS NOT NULL OR user_id IS NOT NULL"
    )
    # The new FKs cascade (a conversation or user delete): partial indexes, as
    # almost every row has neither.
    op.create_index(
        "ix_message_attachments_conversation",
        _ATTACHMENTS,
        ["conversation_id"],
        postgresql_where=sa.text("conversation_id IS NOT NULL"),
    )
    op.create_index(
        "ix_message_attachments_user",
        _ATTACHMENTS,
        ["user_id"],
        postgresql_where=sa.text("user_id IS NOT NULL"),
    )
    op.create_index(
        "ix_message_attachments_pending",
        _ATTACHMENTS,
        ["created_at"],
        postgresql_where=sa.text("message_id IS NULL"),
    )

    op.create_table(
        _FILES,
        sa.Column(
            "session_id",
            UUID(as_uuid=True),
            sa.ForeignKey("environment_sessions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "attachment_id",
            UUID(as_uuid=True),
            sa.ForeignKey("message_attachments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("session_id", "path", name="uq_environment_session_files_path"),
    )
    op.create_index("ix_environment_session_files_attachment", _FILES, ["attachment_id"])

    _rename_shadowing_tools()
    op.execute(f'ALTER TABLE "{_TOOLS}" DROP CONSTRAINT "{_TOOL_NAME_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TOOLS}" ADD CONSTRAINT "{_TOOL_NAME_CONSTRAINT}" '
        f"CHECK ({_tool_name_check(_RESERVED_NEW)})"
    )


def downgrade() -> None:
    op.execute(f'ALTER TABLE "{_TOOLS}" DROP CONSTRAINT "{_TOOL_NAME_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TOOLS}" ADD CONSTRAINT "{_TOOL_NAME_CONSTRAINT}" '
        f"CHECK ({_tool_name_check(_RESERVED_OLD)})"
    )

    op.drop_table(_FILES)

    # Pending uploads have no message: they cannot exist in the old shape.
    op.execute(f"DELETE FROM {_ATTACHMENTS} WHERE message_id IS NULL")
    op.drop_index("ix_message_attachments_pending", table_name=_ATTACHMENTS)
    op.drop_index("ix_message_attachments_user", table_name=_ATTACHMENTS)
    op.drop_index("ix_message_attachments_conversation", table_name=_ATTACHMENTS)
    op.drop_constraint(_PENDING_OWNER, _ATTACHMENTS, type_="check")
    op.drop_column(_ATTACHMENTS, "user_id")
    op.drop_column(_ATTACHMENTS, "conversation_id")
    op.alter_column(_ATTACHMENTS, "message_id", existing_type=UUID(as_uuid=True), nullable=False)
    op.drop_constraint(_ORIGIN_CONSTRAINT, _ATTACHMENTS, type_="check")
    op.drop_column(_ATTACHMENTS, "origin")

    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_OLD_VALUES)}) NOT VALID"
    )
