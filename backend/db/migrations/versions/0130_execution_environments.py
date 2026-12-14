"""Execution environments: kind 'environment', execution_environments,
environment_tools (schema only, no runtime).

Revision ID: 0130
Revises: 0129
Create Date: 2026-10-12

on-demand execution environments an admin defines and attaches
to a persona like any MCP server. Following the "one ``mcp_servers`` row +
1:1 sidecar" pattern of ``api_wrappers`` / ``local_mcp_servers``:

- ``mcp_servers_kind_check`` gains ``environment``;
  ``ck_mcp_servers_base_url_required`` lets an environment, like a local
  server, have no ``base_url``.
- ``execution_environments`` — ``id`` is the PK and the FK to
  ``mcp_servers.id`` (``ON DELETE CASCADE``): ``base_image`` (default
  ``debian:trixie-slim``), ``packages`` TEXT[] (each a Debian package name,
  at most 200), ``internet_access`` / ``exec_tool_enabled`` (both default
  false), ``idle_timeout_seconds`` 60..86400 (default 900),
  ``max_lifetime_seconds`` 300..86400 (default 7200, never below the idle
  timeout), ``max_instances`` 1..50 (default 3), timestamps.
- ``environment_tools`` — many per environment (``ON DELETE CASCADE``):
  ``name`` (a slug, unique per environment, never one of the reserved
  built-ins ``session_start`` / ``session_end`` / ``exec`` / ``read_file`` /
  ``write_file``), ``description``, ``input_schema`` JSONB (an object),
  ``argv_template`` TEXT[] (1..64 tokens, no NULL), ``timeout_seconds``
  1..3600 (default 60), ``read_only`` / ``destructive`` (never both),
  ``position`` (unique per environment, >= 0).
- ``ck_audit_admin_actions_action_type`` gains
  ``execution_environment_created`` / ``_updated`` / ``_deleted``.

Downgrade: refuses while any ``kind='environment'`` server exists (the
narrowed kind CHECK could not be restored over it, and dropping the tables
would silently strand those servers); otherwise drops both tables, restores
both ``mcp_servers`` CHECKs, and restores the action-type CHECK ``NOT VALID``
(``audit_admin_actions`` is append-only — the 0114 / 0120 / 0123
precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

revision = "0130"
down_revision = "0129"
branch_labels = None
depends_on = None

_ENVS = "execution_environments"
_TOOLS = "environment_tools"

_KIND_CHECK = "mcp_servers_kind_check"
_BASE_URL_CHECK = "ck_mcp_servers_base_url_required"

# Frozen as literals (never imported from backend.constants or the enums): a
# migration states the schema as it was decided, whatever a constant later
# becomes.
_KIND_OLD = ("native_mcp", "wrapper", "local")
_KIND_NEW = _KIND_OLD + ("environment",)
_BASE_IMAGE_DEFAULT = "debian:trixie-slim"
_MAX_PACKAGES = 200
_PACKAGE = "[a-z0-9][a-z0-9+.-]*[a-z0-9+.]"
_IDLE_DEFAULT, _IDLE_MIN, _IDLE_MAX = 900, 60, 86400
_LIFETIME_DEFAULT, _LIFETIME_MIN, _LIFETIME_MAX = 7200, 300, 86400
_INSTANCES_DEFAULT, _INSTANCES_MIN, _INSTANCES_MAX = 3, 1, 50
_TOOL_NAME = "[a-z][a-z0-9_]{0,63}"
_RESERVED = ("session_start", "session_end", "exec", "read_file", "write_file")
_ARGV_MAX_TOKENS = 64
_TIMEOUT_DEFAULT, _TIMEOUT_MIN, _TIMEOUT_MAX = 60, 1, 3600

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"
# The 0123 set (nothing in 0124..0129 changed it).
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
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + (
    "execution_environment_created",
    "execution_environment_updated",
    "execution_environment_deleted",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(f'{v!r}' for v in values)})"


def _base_url_expr(no_url_kinds: tuple[str, ...]) -> str:
    return f"{_in('kind', no_url_kinds)} OR base_url IS NOT NULL"


def upgrade() -> None:
    op.drop_constraint(_KIND_CHECK, "mcp_servers", type_="check")
    op.create_check_constraint(_KIND_CHECK, "mcp_servers", _in("kind", _KIND_NEW))
    op.drop_constraint(_BASE_URL_CHECK, "mcp_servers", type_="check")
    op.create_check_constraint(
        _BASE_URL_CHECK, "mcp_servers", _base_url_expr(("local", "environment"))
    )

    op.create_table(
        _ENVS,
        sa.Column(
            "id",
            UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("base_image", sa.Text(), nullable=False, server_default=_BASE_IMAGE_DEFAULT),
        sa.Column(
            "packages",
            ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column("internet_access", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("exec_tool_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "idle_timeout_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_IDLE_DEFAULT)),
        ),
        sa.Column(
            "max_lifetime_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_LIFETIME_DEFAULT)),
        ),
        sa.Column(
            "max_instances",
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_INSTANCES_DEFAULT)),
        ),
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
        sa.CheckConstraint("btrim(base_image) <> ''", name="ck_execution_environments_base_image"),
        sa.CheckConstraint(
            f"cardinality(packages) <= {_MAX_PACKAGES} "
            "AND array_position(packages, NULL) IS NULL "
            # No element may hide a comma: splitting the joined string again
            # must give back as many elements.
            "AND cardinality(string_to_array(array_to_string(packages, ','), ',')) "
            "= cardinality(packages) "
            "AND (cardinality(packages) = 0 OR array_to_string(packages, ',') ~ "
            f"'^{_PACKAGE}(,{_PACKAGE})*$')",
            name="ck_execution_environments_packages",
        ),
        sa.CheckConstraint(
            f"idle_timeout_seconds BETWEEN {_IDLE_MIN} AND {_IDLE_MAX}",
            name="ck_execution_environments_idle_timeout",
        ),
        sa.CheckConstraint(
            f"max_lifetime_seconds BETWEEN {_LIFETIME_MIN} AND {_LIFETIME_MAX}",
            name="ck_execution_environments_max_lifetime",
        ),
        sa.CheckConstraint(
            "idle_timeout_seconds <= max_lifetime_seconds",
            name="ck_execution_environments_idle_within_lifetime",
        ),
        sa.CheckConstraint(
            f"max_instances BETWEEN {_INSTANCES_MIN} AND {_INSTANCES_MAX}",
            name="ck_execution_environments_max_instances",
        ),
    )

    op.create_table(
        _TOOLS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "environment_id",
            UUID(as_uuid=True),
            sa.ForeignKey(f"{_ENVS}.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("input_schema", JSONB(), nullable=False),
        sa.Column("argv_template", ARRAY(sa.Text()), nullable=False),
        sa.Column(
            "timeout_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_TIMEOUT_DEFAULT)),
        ),
        sa.Column("read_only", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("destructive", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("environment_id", "name", name="uq_environment_tools_environment_name"),
        sa.UniqueConstraint(
            "environment_id", "position", name="uq_environment_tools_environment_position"
        ),
        sa.CheckConstraint(
            f"name ~ '^{_TOOL_NAME}$' AND NOT ({_in('name', _RESERVED)})",
            name="ck_environment_tools_name",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(input_schema) = 'object'", name="ck_environment_tools_input_schema"
        ),
        sa.CheckConstraint(
            f"cardinality(argv_template) BETWEEN 1 AND {_ARGV_MAX_TOKENS} "
            "AND array_position(argv_template, NULL) IS NULL",
            name="ck_environment_tools_argv_template",
        ),
        sa.CheckConstraint(
            f"timeout_seconds BETWEEN {_TIMEOUT_MIN} AND {_TIMEOUT_MAX}",
            name="ck_environment_tools_timeout",
        ),
        sa.CheckConstraint("NOT (read_only AND destructive)", name="ck_environment_tools_hints"),
        sa.CheckConstraint("position >= 0", name="ck_environment_tools_position"),
    )

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT, _ACTION_TABLE, _in("action_type", _ACTION_VALUES_NEW)
    )


def downgrade() -> None:
    bind = op.get_bind()
    count = bind.execute(
        sa.text("SELECT count(*) FROM mcp_servers WHERE kind = 'environment'")
    ).scalar_one()
    if count:
        raise RuntimeError(
            f"Refusing to downgrade 0130: {count} execution environment(s) exist "
            "(mcp_servers.kind = 'environment'). Delete them first."
        )

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    # NOT VALID: existing (append-only) execution_environment_* rows survive;
    # new rows are checked against the old set.
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _in("action_type", _ACTION_VALUES_OLD),
        postgresql_not_valid=True,
    )

    op.drop_table(_TOOLS)
    op.drop_table(_ENVS)

    op.drop_constraint(_BASE_URL_CHECK, "mcp_servers", type_="check")
    op.create_check_constraint(_BASE_URL_CHECK, "mcp_servers", _base_url_expr(("local",)))
    op.drop_constraint(_KIND_CHECK, "mcp_servers", type_="check")
    op.create_check_constraint(_KIND_CHECK, "mcp_servers", _in("kind", _KIND_OLD))
