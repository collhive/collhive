"""Built-in tools: kind 'builtin' and builtin_tool_settings.

Revision ID: 0140
Revises: 0139
Create Date: 2026-10-20

Decision 2026-10-20: the built-in tool library is defined in code
(``BuiltinTool`` + a registry) and exposed as ONE ``mcp_servers`` row of kind
``builtin``, seeded at boot (``backend.services.builtin_tools``).

- ``mcp_servers_kind_check`` gains ``builtin``; ``ck_mcp_servers_base_url_required``
  lets a builtin server, like a local or environment one, have no ``base_url``.
- ``ix_mcp_servers_one_builtin``: a partial unique index on ``kind`` where
  ``kind = 'builtin'`` — at most one such row, and the seed's
  ``ON CONFLICT DO NOTHING`` target when two processes boot together.
- ``builtin_tool_settings(tool PK, settings JSONB, updated_at)``: one row per
  tool with saved admin settings; ``ck_builtin_tool_settings_tool`` mirrors
  the ``BuiltinTool`` enum.
- ``ck_audit_admin_actions_action_type`` gains ``builtin_tool_settings_updated``.

Self-contained: nothing is seeded here (the boot seed creates the server row).

Downgrade: refuses while a persona attaches the builtin server, a security
profile names it or a skill declares one of its tools (the rows would be orphaned by the dropped kind), then
deletes the server row, drops the table and index and restores the old
checks. ``audit_admin_actions`` is append-only: its CHECK is restored
``NOT VALID`` (the 0115 / 0125 / 0128 / 0132 / 0137 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0140"
down_revision = "0139"
branch_labels = None
depends_on = None

_KIND_CHECK = "mcp_servers_kind_check"
_BASE_URL_CHECK = "ck_mcp_servers_base_url_required"
_ONE_BUILTIN = "ix_mcp_servers_one_builtin"
_SETTINGS = "builtin_tool_settings"
_TOOL_CHECK = "ck_builtin_tool_settings_tool"

# Frozen as literals (never imported from the enums).
_KIND_OLD = ("native_mcp", "wrapper", "local", "environment")
_KIND_NEW = _KIND_OLD + ("builtin",)
_NO_URL_OLD = ("local", "environment")
_NO_URL_NEW = _NO_URL_OLD + ("builtin",)
_TOOLS = ("download_file",)

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"
# The 0137 set (0138-0139 did not change it).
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
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + ("builtin_tool_settings_updated",)


def _in(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def _base_url_expr(no_url_kinds: tuple[str, ...]) -> str:
    return f"{_in('kind', no_url_kinds)} OR base_url IS NOT NULL"


def upgrade() -> None:
    op.drop_constraint(_KIND_CHECK, "mcp_servers", type_="check")
    op.create_check_constraint(_KIND_CHECK, "mcp_servers", _in("kind", _KIND_NEW))
    op.drop_constraint(_BASE_URL_CHECK, "mcp_servers", type_="check")
    op.create_check_constraint(_BASE_URL_CHECK, "mcp_servers", _base_url_expr(_NO_URL_NEW))
    op.create_index(
        _ONE_BUILTIN,
        "mcp_servers",
        ["kind"],
        unique=True,
        postgresql_where=sa.text("kind = 'builtin'"),
    )

    op.create_table(
        _SETTINGS,
        sa.Column("tool", sa.Text(), primary_key=True),
        sa.Column("settings", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(_in("tool", _TOOLS), name=_TOOL_CHECK),
    )

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT, _ACTION_TABLE, _in("action_type", _ACTION_VALUES_NEW)
    )


def downgrade() -> None:
    bind = op.get_bind()
    attached = bind.execute(
        sa.text(
            "SELECT (SELECT count(*) FROM persona_servers ps JOIN mcp_servers s "
            "ON s.id = ps.mcp_server_id WHERE s.kind = 'builtin') "
            "+ (SELECT count(*) FROM security_profile_servers p JOIN mcp_servers s "
            "ON s.id = p.mcp_server_id WHERE s.kind = 'builtin') "
            "+ (SELECT count(*) FROM security_profile_tools p JOIN mcp_servers s "
            "ON s.id = p.mcp_server_id WHERE s.kind = 'builtin') "
            "+ (SELECT count(*) FROM skill_tools t JOIN mcp_servers s "
            "ON s.id = t.mcp_server_id WHERE s.kind = 'builtin')"
        )
    ).scalar_one()
    if attached:
        raise RuntimeError(
            f"Refusing to downgrade 0140: {attached} persona attachment(s), security "
            "profile entr(ies) or skill tool declaration(s) reference the built-in tools "
            "server. Remove them first."
        )

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _in("action_type", _ACTION_VALUES_OLD),
        postgresql_not_valid=True,
    )

    op.drop_table(_SETTINGS)
    op.execute("DELETE FROM mcp_servers WHERE kind = 'builtin'")
    op.drop_index(_ONE_BUILTIN, table_name="mcp_servers")
    op.drop_constraint(_BASE_URL_CHECK, "mcp_servers", type_="check")
    op.create_check_constraint(_BASE_URL_CHECK, "mcp_servers", _base_url_expr(_NO_URL_OLD))
    op.drop_constraint(_KIND_CHECK, "mcp_servers", type_="check")
    op.create_check_constraint(_KIND_CHECK, "mcp_servers", _in("kind", _KIND_OLD))
