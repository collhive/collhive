"""Definition imports: where a workspace or service came from.

Revision ID: 0179
Revises: 0178
Create Date: 2026-11-02

An admin can import a workspace or service from a definition file (a zip, or a bare
``definition.yaml`` for a workspace). The record it creates is an ordinary one; this table
remembers where it came from.

* ``definition_imports`` (insert-only from code): ``server_id`` FK ``mcp_servers`` CASCADE,
  ``kind`` (``workspace | service``), the definition's own ``definition_id`` and
  ``definition_version`` (external references - the record's name is its display name),
  ``source`` (NULL for an uploaded file; a catalogue source fills it later), ``files`` JSONB
  ``[{path, sha256, size}]``, ``service_revision_id`` FK ``service_revisions`` SET NULL (the first
  version a service import queued), ``imported_by`` FK ``users`` SET NULL, ``imported_at``.
* ``ck_audit_admin_actions_action_type`` gains ``definition_imported``.

Downgrade drops the table and restores the admin-action CHECK ``NOT VALID`` (the audit table is
append-only - the 0153 / 0155 / 0165 / 0168 / 0175 / 0177 precedent). The action list is frozen
here as literals, never imported.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0179"
down_revision = "0178"
branch_labels = None
depends_on = None

_ADMIN_TABLE = "audit_admin_actions"
_ADMIN_CK = "ck_audit_admin_actions_action_type"

# Frozen as literals: the set 0177 left, then this migration's addition.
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
)
_ADMIN_NEW = _ADMIN_OLD + ("definition_imported",)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.create_table(
        "definition_imports",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "server_id",
            UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("definition_id", sa.Text(), nullable=False),
        sa.Column("definition_version", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=True),
        sa.Column("files", JSONB(), nullable=False),
        sa.Column(
            "service_revision_id",
            UUID(as_uuid=True),
            sa.ForeignKey("service_revisions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "imported_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")
        ),
        sa.Column(
            "imported_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            _in_expr("kind", ("workspace", "service")), name="ck_definition_imports_kind"
        ),
        sa.CheckConstraint("jsonb_typeof(files) = 'array'", name="ck_definition_imports_files"),
    )
    op.create_index(
        "ix_definition_imports_server", "definition_imports", ["server_id", "imported_at"]
    )
    op.drop_constraint(_ADMIN_CK, _ADMIN_TABLE, type_="check")
    op.create_check_constraint(_ADMIN_CK, _ADMIN_TABLE, _in_expr("action_type", _ADMIN_NEW))


def downgrade() -> None:
    op.drop_constraint(_ADMIN_CK, _ADMIN_TABLE, type_="check")
    op.create_check_constraint(
        _ADMIN_CK, _ADMIN_TABLE, _in_expr("action_type", _ADMIN_OLD), postgresql_not_valid=True
    )
    op.drop_index("ix_definition_imports_server", table_name="definition_imports")
    op.drop_table("definition_imports")
