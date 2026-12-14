"""The helper library: scripts the model keeps for itself.

Revision ID: 0149
Revises: 0148
Create Date: 2026-10-21

Decisions 2026-10-21: a helper is private per user x persona x
environment; limits are admin-set per environment; helpers are listed in the
tool description and copied read-only into a session; admins see and delete.

- ``execution_environments.helper_max_count`` (default 20, 1-100) and
  ``helper_max_bytes`` (default 65536, 1024-262144), each with a CHECK.
- ``environment_helpers``: the helpers. FKs to ``users``, ``personas`` and
  ``execution_environments`` all CASCADE. ``content`` is BYTEA, encrypted with
  the owner's per-user key (pgcrypto). Unique per (user, persona,
  environment, lower(name)).
- ``environment_session_helper_syncs``: which persona's helpers a live
  session's ``/work/helpers`` holds, and their digest (CASCADE from the session).
- ``ck_builtin_tool_settings_tool`` gains ``save_helper`` and ``delete_helper``.
- ``ck_audit_admin_actions_action_type`` gains ``environment_helper_deleted``.
- A stray NULL ``tool_names`` of the built-in server (which would follow the
  manifest and so grant the new tools) becomes the explicit earlier list.

Downgrade: refuses while a ``persona_servers`` row, a security-profile tool or
a skill tool names one of the two tools (as 0143 does); drops the tables and
columns; the append-only audit CHECK returns ``NOT VALID``.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0149"
down_revision = "0148"
branch_labels = None
depends_on = None

_TOOL_CHECK = "ck_builtin_tool_settings_tool"
_TOOLS_OLD = (
    "download_file",
    "list_my_skills",
    "read_my_skill",
    "create_my_skill",
    "update_my_skill",
    "delete_my_skill",
    "suggest_next_prompt",
)
_NEW_TOOLS = ("save_helper", "delete_helper")
_TOOLS_NEW = _TOOLS_OLD + _NEW_TOOLS

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"
# The 0140 set.
_ACTION_VALUES_OLD = (
    "skill_drafted",
    "skill_confirmed",
    "rbac_suggested",
    "rbac_confirmed",
    "mcp_discovered",
    "config_fix_applied",
    "agent_draft",
    "provider_deleted",
    "model_created",
    "model_updated",
    "model_deleted",
    "wrapper_created",
    "wrapper_updated",
    "wrapper_deleted",
    "wrapper_discovery_drafted",
    "wrapper_operation_tested",
    "role_created",
    "role_updated",
    "role_deleted",
    "local_server_created",
    "local_server_updated",
    "local_server_deleted",
    "local_server_tools_promoted",
    "chat_policy_updated",
    "automation_block_created",
    "automation_block_updated",
    "automation_block_deleted",
    "persona_created",
    "persona_updated",
    "persona_deleted",
    "persona_skill_attached",
    "persona_skill_detached",
    "persona_granted",
    "persona_revoked",
    "blueprint_created",
    "blueprint_updated",
    "blueprint_deleted",
    "blueprint_published",
    "blueprint_unpublished",
    "persona_automation_attached",
    "persona_automation_detached",
    "user_created",
    "user_credential_reset",
    "user_deactivated",
    "user_reactivated",
    "user_role_changed",
    "user_deleted",
    "user_persona_connected",
    "user_persona_disconnected",
    "security_profile_created",
    "security_profile_updated",
    "security_profile_deleted",
    "user_security_profile_changed",
    "persona_server_attached",
    "persona_server_updated",
    "persona_server_detached",
    "user_debug_enabled_changed",
    "model_chain_created",
    "model_chain_updated",
    "model_chain_deleted",
    "execution_environment_created",
    "execution_environment_updated",
    "execution_environment_deleted",
    "execution_environment_build_requested",
    "execution_environment_test_requested",
    "environment_session_stopped",
    "builtin_tool_settings_updated",
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + ("environment_helper_deleted",)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.add_column(
        "execution_environments",
        sa.Column("helper_max_count", sa.Integer(), nullable=False, server_default=sa.text("20")),
    )
    op.add_column(
        "execution_environments",
        sa.Column(
            "helper_max_bytes", sa.Integer(), nullable=False, server_default=sa.text("65536")
        ),
    )
    op.create_check_constraint(
        "ck_execution_environments_helper_max_count",
        "execution_environments",
        "helper_max_count BETWEEN 1 AND 100",
    )
    op.create_check_constraint(
        "ck_execution_environments_helper_max_bytes",
        "execution_environments",
        "helper_max_bytes BETWEEN 1024 AND 262144",
    )

    op.create_table(
        "environment_helpers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "persona_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("personas.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "environment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("execution_environments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("last_used_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.CheckConstraint("btrim(name) <> ''", name="ck_environment_helpers_name"),
        sa.CheckConstraint("byte_size >= 0", name="ck_environment_helpers_byte_size"),
    )
    op.create_index(
        "uq_environment_helpers_scope_name",
        "environment_helpers",
        ["user_id", "persona_id", "environment_id", sa.text("lower(name)")],
        unique=True,
    )
    op.create_index("ix_environment_helpers_environment", "environment_helpers", ["environment_id"])
    op.create_index("ix_environment_helpers_persona", "environment_helpers", ["persona_id"])

    op.create_table(
        "environment_session_helper_syncs",
        sa.Column(
            "session_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("environment_sessions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("persona_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column(
            "synced_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    op.drop_constraint(_TOOL_CHECK, "builtin_tool_settings", type_="check")
    op.create_check_constraint(_TOOL_CHECK, "builtin_tool_settings", _in("tool", _TOOLS_NEW))
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT, _ACTION_TABLE, _in("action_type", _ACTION_VALUES_NEW)
    )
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
            "AND ps.tool_names && CAST(:names AS text[])) "
            "+ (SELECT count(*) FROM security_profile_tools p JOIN mcp_servers s "
            "ON s.id = p.mcp_server_id WHERE s.kind = 'builtin' "
            "AND p.mcp_tool = ANY(CAST(:names AS text[]))) "
            "+ (SELECT count(*) FROM skill_tools t JOIN mcp_servers s "
            "ON s.id = t.mcp_server_id WHERE s.kind = 'builtin' "
            "AND t.mcp_tool = ANY(CAST(:names AS text[])))"
        ),
        {"names": list(_NEW_TOOLS)},
    ).scalar_one()
    if named:
        raise RuntimeError(
            f"Refusing to downgrade 0149: {named} persona attachment(s), security profile "
            "entr(ies) or skill tool declaration(s) name save_helper or delete_helper. "
            "Remove them first."
        )
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    # NOT VALID: existing (append-only) rows survive; new rows are checked
    # against the old set.
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _in("action_type", _ACTION_VALUES_OLD),
        postgresql_not_valid=True,
    )
    op.drop_constraint(_TOOL_CHECK, "builtin_tool_settings", type_="check")
    op.create_check_constraint(_TOOL_CHECK, "builtin_tool_settings", _in("tool", _TOOLS_OLD))
    op.drop_table("environment_session_helper_syncs")
    op.drop_index("ix_environment_helpers_persona", table_name="environment_helpers")
    op.drop_index("ix_environment_helpers_environment", table_name="environment_helpers")
    op.drop_index("uq_environment_helpers_scope_name", table_name="environment_helpers")
    op.drop_table("environment_helpers")
    op.drop_constraint(
        "ck_execution_environments_helper_max_bytes", "execution_environments", type_="check"
    )
    op.drop_constraint(
        "ck_execution_environments_helper_max_count", "execution_environments", type_="check"
    )
    op.drop_column("execution_environments", "helper_max_bytes")
    op.drop_column("execution_environments", "helper_max_count")
