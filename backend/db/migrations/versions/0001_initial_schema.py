"""initial schema

Revision ID: 0001
Revises:
Create Date: 2026-04-22

"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID, JSONB, ARRAY

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")

    # --- no FK dependencies ---

    op.create_table(
        "roles",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.Text, nullable=False, unique=True),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    op.create_table(
        "llm_providers",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.Text, nullable=False, unique=True),
        sa.Column("base_url", sa.Text, nullable=False),
        sa.Column("org_id", sa.Text, nullable=True),
        sa.Column("default_params", JSONB, nullable=True),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default="true"),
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
    )

    op.create_table(
        "mcp_servers",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.Text, nullable=False, unique=True),
        sa.Column("display_name", sa.Text, nullable=False),
        sa.Column("base_url", sa.Text, nullable=False),
        sa.Column("auth_type", sa.Text, nullable=True),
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
    )

    op.create_table(
        "tenant_config",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_name", sa.Text, nullable=False),
        sa.Column("app_display_name", sa.Text, nullable=False),
        sa.Column("logo_url", sa.Text, nullable=True),
        sa.Column("primary_color", sa.Text, nullable=True),
        sa.Column("welcome_message", sa.Text, nullable=True),
        sa.Column("support_email", sa.Text, nullable=True),
        sa.Column("min_app_version", sa.Text, nullable=True),
        sa.Column("min_version_updated_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "detailed_view_mode", sa.Text, nullable=False, server_default=sa.text("'default_off'")
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "detailed_view_mode IN ('locked_on', 'default_on', 'default_off', 'locked_off')",
            name="ck_tenant_config_detailed_view_mode",
        ),
    )

    # --- depends on llm_providers ---

    op.create_table(
        "llm_models",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "provider_id", UUID(as_uuid=True), sa.ForeignKey("llm_providers.id"), nullable=False
        ),
        sa.Column("model_identifier", sa.Text, nullable=False),
        sa.Column("display_name", sa.Text, nullable=False),
        sa.Column("context_window", sa.Integer, nullable=True),
        sa.Column("cost_per_1k_input_tokens", sa.Numeric, nullable=True),
        sa.Column("cost_per_1k_output_tokens", sa.Numeric, nullable=True),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default="true"),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    op.create_table(
        "llm_provider_credentials",
        sa.Column(
            "provider_id", UUID(as_uuid=True), sa.ForeignKey("llm_providers.id"), primary_key=True
        ),
        sa.Column("api_key", sa.LargeBinary, nullable=False),
        sa.Column("rotated_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )

    # --- depends on llm_models ---

    op.create_table(
        "skill_groups",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.Text, nullable=False, unique=True),
        sa.Column("display_name", sa.Text, nullable=False),
        sa.Column(
            "subagent_model_id", UUID(as_uuid=True), sa.ForeignKey("llm_models.id"), nullable=False
        ),
        sa.Column("subagent_model_updated_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("persona_name", sa.Text, nullable=True),
        sa.Column("persona_icon_url", sa.Text, nullable=True),
        sa.Column("persona_description", sa.Text, nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    op.create_table(
        "system_config",
        sa.Column("id", sa.SmallInteger, primary_key=True),
        sa.Column("platform_version", sa.Text, nullable=False),
        sa.Column("update_channel", sa.Text, nullable=False, server_default=sa.text("'stable'")),
        sa.Column("offline_mode", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column(
            "supervisor_model_id", UUID(as_uuid=True), sa.ForeignKey("llm_models.id"), nullable=True
        ),
        sa.Column(
            "admin_agent_model_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id"),
            nullable=True,
        ),
        sa.Column("last_migration", sa.Text, nullable=True),
        sa.Column("maintenance_mode", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("maintenance_message", sa.Text, nullable=True),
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
        sa.CheckConstraint("id = 1", name="ck_system_config_singleton"),
        sa.CheckConstraint(
            "update_channel IN ('stable', 'beta')",
            name="ck_system_config_update_channel",
        ),
    )
    # Seed the singleton row so the rest of the platform can UPDATE without
    # branching on existence. platform_version is a placeholder — backend
    # startup overwrites it with the real version.
    op.execute("INSERT INTO system_config (id, platform_version) VALUES (1, '0.0.0')")

    # --- depends on skill_groups + llm_models ---

    op.create_table(
        "skills",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.Text, nullable=False, unique=True),
        sa.Column("display_name", sa.Text, nullable=False),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("group_id", UUID(as_uuid=True), sa.ForeignKey("skill_groups.id"), nullable=False),
        sa.Column(
            "subagent_model_id", UUID(as_uuid=True), sa.ForeignKey("llm_models.id"), nullable=True
        ),
        sa.Column("subagent_model_updated_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("mcp_server", sa.Text, nullable=False),
        sa.Column("mcp_tool", sa.Text, nullable=False),
        sa.Column("role_grant_opt_in", sa.Boolean, nullable=False, server_default="false"),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    # --- depends on roles ---

    op.create_table(
        "users",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("email", sa.Text, nullable=False, unique=True),
        sa.Column("display_name", sa.Text, nullable=False),
        sa.Column("sso_subject", sa.Text, nullable=False, unique=True),
        sa.Column("role_id", UUID(as_uuid=True), sa.ForeignKey("roles.id"), nullable=False),
        sa.Column(
            "active",
            sa.Boolean,
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("last_seen_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    # --- depends on roles + skills + skill_groups ---

    op.create_table(
        "role_skill_assignments",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("role_id", UUID(as_uuid=True), sa.ForeignKey("roles.id"), nullable=False),
        sa.Column("skill_id", UUID(as_uuid=True), sa.ForeignKey("skills.id"), nullable=True),
        sa.Column(
            "skill_group_id", UUID(as_uuid=True), sa.ForeignKey("skill_groups.id"), nullable=True
        ),
        sa.Column("grant_type", sa.Text, nullable=False),
        sa.Column("granted_by", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "(skill_id IS NULL AND skill_group_id IS NOT NULL)"
            " OR (skill_id IS NOT NULL AND skill_group_id IS NULL)",
            name="ck_role_skill_assignments_exactly_one_target",
        ),
        sa.CheckConstraint(
            "grant_type IN ('grant', 'deny')",
            name="ck_role_skill_assignments_grant_type",
        ),
    )
    op.create_index(
        "uq_role_skill_assignments_role_skill",
        "role_skill_assignments",
        ["role_id", "skill_id"],
        unique=True,
        postgresql_where=sa.text("skill_id IS NOT NULL"),
    )
    op.create_index(
        "uq_role_skill_assignments_role_group",
        "role_skill_assignments",
        ["role_id", "skill_group_id"],
        unique=True,
        postgresql_where=sa.text("skill_group_id IS NOT NULL"),
    )

    # --- depends on users ---

    op.create_table(
        "oauth_tokens",
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id"),
            primary_key=True,
        ),
        sa.Column(
            "mcp_server_id",
            UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("access_token", sa.LargeBinary, nullable=False),
        sa.Column("refresh_token", sa.LargeBinary, nullable=True),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("scopes", ARRAY(sa.Text), nullable=True),
    )

    # --- depends on users + llm_models ---

    op.create_table(
        "audit_events",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "timestamp",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("user_role", sa.Text, nullable=False),
        sa.Column("skill_group", sa.Text, nullable=True),
        sa.Column("skill_name", sa.Text, nullable=True),
        sa.Column(
            "supervisor_model_id", UUID(as_uuid=True), sa.ForeignKey("llm_models.id"), nullable=True
        ),
        sa.Column(
            "subagent_model_id", UUID(as_uuid=True), sa.ForeignKey("llm_models.id"), nullable=True
        ),
        sa.Column("token_usage", JSONB, nullable=True),
        sa.Column("mcp_server", sa.Text, nullable=True),
        sa.Column("mcp_tool", sa.Text, nullable=True),
        sa.Column("arguments", JSONB, nullable=True),
        sa.Column("response_summary", sa.Text, nullable=True),
        sa.Column("latency_ms", sa.Integer, nullable=True),
        sa.Column("status", sa.Text, nullable=False),
        sa.CheckConstraint(
            "status IN ('success', 'rbac_denied', 'clarification_requested', 'error')",
            name="ck_audit_events_status",
        ),
    )
    op.create_index("ix_audit_events_timestamp", "audit_events", ["timestamp"])

    # --- depends on audit_events ---

    op.create_table(
        "agent_trace_events",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "audit_event_id", UUID(as_uuid=True), sa.ForeignKey("audit_events.id"), nullable=False
        ),
        sa.Column("sequence", sa.Integer, nullable=False),
        sa.Column("event_type", sa.Text, nullable=False),
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column("payload", JSONB, nullable=True),
        sa.Column(
            "timestamp",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "event_type IN ('group_routed', 'tool_called', 'tool_result', 'rbac_check',"
            " 'clarification_requested', 'error')",
            name="ck_agent_trace_events_event_type",
        ),
    )

    # --- depends on users + agent_trace_events ---

    op.create_table(
        "admin_actions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "timestamp",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("admin_user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("action_type", sa.Text, nullable=False),
        sa.Column("prompt", sa.Text, nullable=True),
        sa.Column("draft_payload", JSONB, nullable=True),
        sa.Column("confirmed_payload", JSONB, nullable=True),
        sa.Column("agent_actions", ARRAY(JSONB), nullable=True),
        sa.Column("tables_written", ARRAY(sa.Text), nullable=True),
        sa.Column(
            "agent_trace_id",
            UUID(as_uuid=True),
            sa.ForeignKey("agent_trace_events.id"),
            nullable=True,
        ),
        sa.Column("status", sa.Text, nullable=False),
        sa.CheckConstraint(
            "status IN ('drafted', 'confirmed', 'rejected', 'failed')",
            name="ck_admin_actions_status",
        ),
        sa.CheckConstraint(
            "action_type IN ('skill_drafted', 'skill_confirmed', 'rbac_suggested',"
            " 'rbac_confirmed', 'mcp_discovered', 'config_fix_applied')",
            name="ck_admin_actions_action_type",
        ),
    )


def downgrade() -> None:
    op.drop_table("admin_actions")
    op.drop_table("agent_trace_events")
    op.drop_index("ix_audit_events_timestamp", "audit_events")
    op.drop_table("audit_events")
    op.drop_table("oauth_tokens")
    op.drop_table("role_skill_assignments")
    op.drop_table("users")
    op.drop_table("skills")
    op.drop_table("system_config")
    op.drop_table("skill_groups")
    op.drop_table("llm_provider_credentials")
    op.drop_table("llm_models")
    op.drop_table("tenant_config")
    op.drop_table("mcp_servers")
    op.drop_table("llm_providers")
    op.drop_table("roles")
    op.execute("DROP EXTENSION IF EXISTS pgcrypto")
