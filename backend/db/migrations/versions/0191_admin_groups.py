"""Admin groups: schema.

Revision ID: 0191
Revises: 0190
Create Date: 2026-11-13

An admin manages access per group as well as per user. This change is the schema only;
no reader uses it yet.

- ``groups``: ``id``; ``name`` (display name, unique case-insensitively through a unique index
  on ``lower(name)``, no slug column); ``security_profile_id`` (nullable, ON DELETE SET
  NULL); ``profile_precedence`` (INTEGER NOT NULL, UNIQUE, DEFERRABLE INITIALLY DEFERRED so a
  reorder can swap values in one transaction; lower = higher precedence);
  ``debug_enabled``; ``usage_visibility`` (CHECK ``none | tokens | tokens_and_cost``, as
  ``users.usage_visibility``); ``members_are_admins``; timestamps.
- ``group_members``: ``UNIQUE(group_id, user_id)``, both FKs CASCADE, index on ``user_id``.
- ``group_personas``: ``UNIQUE(group_id, persona_id)``, both FKs CASCADE, index on
  ``persona_id``.
- ``ck_audit_admin_actions_action_type`` gains the twelve ``group_*`` values (mirrors
  ``AdminActionType``).

Downgrade drops the three tables and restores the previous action-type CHECK ``NOT VALID``
(the 0169 precedent): the audit table is append-only, so a ``group_*`` row written while 0191
was applied can never be removed. The value sets are frozen here as literals, never imported.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0191"
down_revision = "0190"
branch_labels = None
depends_on = None

_NOW = sa.text("now()")
_VISIBILITY_VALUES = ("none", "tokens", "tokens_and_cost")

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"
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
    "user_usage_visibility_changed",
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
    "service_tool_settings_updated",
    "service_tools_read",
    "service_session_ended",
    "sandbox_runner_created",
    "sandbox_runner_updated",
    "sandbox_runner_deleted",
    "sandbox_runner_token_set",
    "sandbox_runner_token_cleared",
    "sandbox_runner_default_changed",
    "environment_runner_changed",
    "service_runner_changed",
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + (
    "group_created",
    "group_renamed",
    "group_deleted",
    "group_member_added",
    "group_member_removed",
    "group_persona_connected",
    "group_persona_disconnected",
    "group_security_profile_changed",
    "group_precedence_changed",
    "group_debug_enabled_changed",
    "group_usage_visibility_changed",
    "group_admin_flag_changed",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({quoted})"


def upgrade() -> None:
    op.create_table(
        "groups",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "security_profile_id",
            UUID(as_uuid=True),
            sa.ForeignKey("security_profiles.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("profile_precedence", sa.Integer(), nullable=False),
        sa.Column("debug_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("usage_visibility", sa.Text(), nullable=False, server_default=sa.text("'none'")),
        sa.Column(
            "members_are_admins", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=_NOW),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=_NOW),
        sa.UniqueConstraint(
            "profile_precedence",
            name="uq_groups_profile_precedence",
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.CheckConstraint(
            _in("usage_visibility", _VISIBILITY_VALUES), name="ck_groups_usage_visibility"
        ),
    )
    op.create_index("uq_groups_name_lower", "groups", [sa.text("lower(name)")], unique=True)
    op.create_index("ix_groups_security_profile_id", "groups", ["security_profile_id"])

    op.create_table(
        "group_members",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "group_id",
            UUID(as_uuid=True),
            sa.ForeignKey("groups.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=_NOW),
        sa.UniqueConstraint("group_id", "user_id", name="uq_group_members_group_user"),
    )
    op.create_index("ix_group_members_user_id", "group_members", ["user_id"])

    op.create_table(
        "group_personas",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "group_id",
            UUID(as_uuid=True),
            sa.ForeignKey("groups.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "persona_id",
            UUID(as_uuid=True),
            sa.ForeignKey("personas.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=_NOW),
        sa.UniqueConstraint("group_id", "persona_id", name="uq_group_personas_group_persona"),
    )
    op.create_index("ix_group_personas_persona_id", "group_personas", ["persona_id"])

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT, _ACTION_TABLE, _in("action_type", _ACTION_VALUES_NEW)
    )


def downgrade() -> None:
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    # NOT VALID: existing (append-only) group_* rows survive; new rows are checked against
    # the old set.
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _in("action_type", _ACTION_VALUES_OLD),
        postgresql_not_valid=True,
    )
    op.drop_table("group_personas")
    op.drop_table("group_members")
    op.drop_table("groups")
