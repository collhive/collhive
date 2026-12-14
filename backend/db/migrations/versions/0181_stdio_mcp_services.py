"""Existing stdio MCP servers as services.

Revision ID: 0181
Revises: 0180
Create Date: 2026-11-03

* ``ck_services_runtime`` / ``ck_service_revisions_runtime`` gain ``stdio_mcp``: a service
  whose source is a launch spec naming an installed MCP package, run once per call by
  CollHive's bridge.
* ``ck_services_pip_packages`` / ``ck_services_npm_packages`` allow a non-empty list for
  ``stdio_mcp`` as well (the service layer derives the one package from the launch spec).
* ``environment_builds.mcp_program``: the bin the image must hold, frozen with the build
  (NULL for every other build).
* ``service_tool_settings``: an admin's live per-tool settings of a service (``enabled``,
  and ``read_only`` / ``destructive`` overrides, NULL = the server's annotation), keyed by
  tool name (letters, digits, ``_`` and ``-``, as an MCP server names them), CASCADE from
  ``services``. ``description`` overrides the server's description for the model (NULL =
  the server's; 1 to 8000 characters).
* ``ck_audit_admin_actions_action_type`` gains ``service_tool_settings_updated`` and
  ``service_tools_read``.

Downgrade refuses while any ``stdio_mcp`` service exists (the narrowed CHECKs could not be
restored over it); otherwise it drops the table and column, restores the CHECKs, and
restores the admin-action CHECK ``NOT VALID`` (the audit table is append-only - the 0153 /
0165 / 0168 / 0175 / 0177 / 0179 / 0180 precedent). The action list and the package patterns
are frozen here as literals, never imported.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0181"
down_revision = "0180"
branch_labels = None
depends_on = None

_SERVICES = "services"
_REVISIONS = "service_revisions"
_BUILDS = "environment_builds"
_SETTINGS = "service_tool_settings"
_ADMIN_TABLE = "audit_admin_actions"
_ADMIN_CK = "ck_audit_admin_actions_action_type"
_MAX_SPECS = 200

# The patterns of backend/environments/image.py at this revision (0170's, unchanged).
_PIP = (
    r"(?![^ ]*\.(?:[wW][hH][lL]|[zZ][iI][pP]|[tT][aA][rR]|[tT][gG][zZ]|[tT][aA][rR]\.["
    r"gG][zZ]|[tT][aA][rR]\.[bB][zZ]2|[tT][bB][zZ]|[tT][aA][rR]\.[xX][zZ]|[tT][xX][zZ]"
    r")(?:[=!<>~, ]|$))[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?(?:(?:==|!=|<=|>"
    r"=|~=|<|>)[0-9A-Za-z][0-9A-Za-z.+!_*-]{0,63}(?:,(?:==|!=|<=|>=|~=|<|>)[0-9A-Za-z]"
    r"[0-9A-Za-z.+!_*-]{0,63}){0,7})?"
)
_NPM = (
    r"(?![^ ]*\.(?:[wW][hH][lL]|[zZ][iI][pP]|[tT][aA][rR]|[tT][gG][zZ]|[tT][aA][rR]\.["
    r"gG][zZ]|[tT][aA][rR]\.[bB][zZ]2|[tT][bB][zZ]|[tT][aA][rR]\.[xX][zZ]|[tT][xX][zZ]"
    r")(?:@| |$))(?:@[a-z0-9](?:[a-z0-9._~-]{0,212}[a-z0-9])?/)?[a-z0-9](?:[a-z0-9._~-"
    r"]{0,212}[a-z0-9])?(?:@[0-9A-Za-z^~<>=*][0-9A-Za-z.+^~<>=*-]{0,63})?"
)

# Frozen as literals: the set 0180 left, then this migration's additions.
_ADMIN_OLD = (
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
    "environment_helper_deleted",
    "user_usage_visibility_changed",
    "service_created",
    "service_updated",
    "service_deleted",
    "service_build_requested",
    "service_revision_requested",
    "service_published",
    "service_secret_set",
    "service_secret_cleared",
    "service_tried",
    "service_container_stopped",
    "tool_ask_mode_changed",
    "automation_step_tools_approved",
    "definition_imported",
    "definition_source_created",
    "definition_source_updated",
    "definition_source_deleted",
    "definition_source_token_set",
    "definition_source_token_cleared",
    "definition_updated",
)
_ADMIN_NEW = _ADMIN_OLD + (
    "service_tool_settings_updated",
    "service_tools_read",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(f"'{v}'" for v in values)})"


def _spec_check(column: str, pattern: str, enabled: str) -> str:
    return (
        f"cardinality({column}) <= {_MAX_SPECS} "
        f"AND array_position({column}, NULL) IS NULL "
        f"AND cardinality(string_to_array(array_to_string({column}, ' '), ' ')) "
        f"= cardinality({column}) "
        f"AND (cardinality({column}) = 0 OR "
        f"({enabled} AND array_to_string({column}, ' ') ~ '^{pattern}( {pattern})*$'))"
    )


def upgrade() -> None:
    op.drop_constraint("ck_services_runtime", _SERVICES, type_="check")
    op.create_check_constraint(
        "ck_services_runtime", _SERVICES, _in("runtime", ("python", "node", "stdio_mcp"))
    )
    op.drop_constraint("ck_service_revisions_runtime", _REVISIONS, type_="check")
    op.create_check_constraint(
        "ck_service_revisions_runtime", _REVISIONS, _in("runtime", ("python", "node", "stdio_mcp"))
    )
    op.drop_constraint("ck_services_pip_packages", _SERVICES, type_="check")
    op.create_check_constraint(
        "ck_services_pip_packages",
        _SERVICES,
        _spec_check("pip_packages", _PIP, "runtime IN ('python', 'stdio_mcp')"),
    )
    op.drop_constraint("ck_services_npm_packages", _SERVICES, type_="check")
    op.create_check_constraint(
        "ck_services_npm_packages",
        _SERVICES,
        _spec_check("npm_packages", _NPM, "runtime IN ('node', 'stdio_mcp')"),
    )
    op.add_column(_BUILDS, sa.Column("mcp_program", sa.Text(), nullable=True))

    op.create_table(
        _SETTINGS,
        sa.Column(
            "service_id",
            UUID(as_uuid=True),
            sa.ForeignKey("services.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("tool_name", sa.Text(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("read_only", sa.Boolean(), nullable=True),
        sa.Column("destructive", sa.Boolean(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("updated_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.CheckConstraint(
            "NOT (coalesce(read_only, false) AND coalesce(destructive, false))",
            name="ck_service_tool_settings_hints",
        ),
        sa.CheckConstraint(
            "description IS NULL OR (btrim(description) <> '' AND char_length(description) <= 8000)",
            name="ck_service_tool_settings_description",
        ),
        sa.CheckConstraint(
            "tool_name ~ '^[A-Za-z0-9_-]{1,64}$'", name="ck_service_tool_settings_name"
        ),
    )

    op.drop_constraint(_ADMIN_CK, _ADMIN_TABLE, type_="check")
    op.create_check_constraint(_ADMIN_CK, _ADMIN_TABLE, _in("action_type", _ADMIN_NEW))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM services WHERE runtime = 'stdio_mcp' LIMIT 1")).first():
        raise RuntimeError(
            "Cannot downgrade 0181 while a stdio_mcp service exists: delete it first."
        )
    op.drop_constraint(_ADMIN_CK, _ADMIN_TABLE, type_="check")
    op.create_check_constraint(
        _ADMIN_CK, _ADMIN_TABLE, _in("action_type", _ADMIN_OLD), postgresql_not_valid=True
    )
    op.drop_table(_SETTINGS)
    op.drop_column(_BUILDS, "mcp_program")
    op.drop_constraint("ck_services_npm_packages", _SERVICES, type_="check")
    op.create_check_constraint(
        "ck_services_npm_packages", _SERVICES, _spec_check("npm_packages", _NPM, "runtime = 'node'")
    )
    op.drop_constraint("ck_services_pip_packages", _SERVICES, type_="check")
    op.create_check_constraint(
        "ck_services_pip_packages",
        _SERVICES,
        _spec_check("pip_packages", _PIP, "runtime = 'python'"),
    )
    op.drop_constraint("ck_service_revisions_runtime", _REVISIONS, type_="check")
    op.create_check_constraint(
        "ck_service_revisions_runtime", _REVISIONS, _in("runtime", ("python", "node"))
    )
    op.drop_constraint("ck_services_runtime", _SERVICES, type_="check")
    op.create_check_constraint("ck_services_runtime", _SERVICES, _in("runtime", ("python", "node")))
