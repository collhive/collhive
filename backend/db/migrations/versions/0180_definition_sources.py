"""Definition sources: where definitions are downloaded from.

Revision ID: 0180
Revises: 0179
Create Date: 2026-11-03

* ``definition_sources``: an admin-configured HTTPS base URL serving ``index.json`` and the
  definition files. ``display_name`` (unique case-insensitively, the only name),
  ``base_url``, ``token`` (pgcrypto BYTEA, write-only, nullable), ``enabled``, the cached
  catalogue (``catalog`` JSONB, ``fetched_at``, ``fetch_error``), and created / updated with by
  whom (FK ``users`` SET NULL).
* ``definition_imports`` gains ``source_id`` (FK ``definition_sources`` SET NULL) and ``action``
  (``import | update``, CHECK, default ``import``).
* ``ck_audit_admin_actions_action_type`` gains the six definition-source actions.

Downgrade drops the columns and the table and restores the admin-action CHECK ``NOT VALID``
(the audit table is append-only - the 0153 / 0155 / 0165 / 0168 / 0175 / 0177 / 0179
precedent). The action list is frozen here as literals, never imported.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0180"
down_revision = "0179"
branch_labels = None
depends_on = None

_ADMIN_TABLE = "audit_admin_actions"
_ADMIN_CK = "ck_audit_admin_actions_action_type"

# Frozen as literals: the set 0179 left, then this migration's additions.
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
)
_ADMIN_NEW = _ADMIN_OLD + (
    "definition_source_created",
    "definition_source_updated",
    "definition_source_deleted",
    "definition_source_token_set",
    "definition_source_token_cleared",
    "definition_updated",
)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.create_table(
        "definition_sources",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("token", sa.LargeBinary(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("catalog", JSONB(), nullable=True),
        sa.Column("fetched_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("fetch_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("created_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("updated_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
    )
    op.create_index(
        "ux_definition_sources_display_name_lower",
        "definition_sources",
        [sa.text("lower(display_name)")],
        unique=True,
    )
    op.add_column(
        "definition_imports",
        sa.Column(
            "source_id",
            UUID(as_uuid=True),
            sa.ForeignKey("definition_sources.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "definition_imports",
        sa.Column("action", sa.Text(), nullable=False, server_default="import"),
    )
    op.create_check_constraint(
        "ck_definition_imports_action",
        "definition_imports",
        _in_expr("action", ("import", "update")),
    )
    op.drop_constraint(_ADMIN_CK, _ADMIN_TABLE, type_="check")
    op.create_check_constraint(_ADMIN_CK, _ADMIN_TABLE, _in_expr("action_type", _ADMIN_NEW))


def downgrade() -> None:
    op.drop_constraint(_ADMIN_CK, _ADMIN_TABLE, type_="check")
    op.create_check_constraint(
        _ADMIN_CK, _ADMIN_TABLE, _in_expr("action_type", _ADMIN_OLD), postgresql_not_valid=True
    )
    op.drop_constraint("ck_definition_imports_action", "definition_imports", type_="check")
    op.drop_column("definition_imports", "action")
    op.drop_column("definition_imports", "source_id")
    op.drop_index("ux_definition_sources_display_name_lower", table_name="definition_sources")
    op.drop_table("definition_sources")
