"""Security profiles.

Revision ID: 0105
Revises: 0104
Create Date: 2026-09-24

Additive only — the fourth slice of the target model
(``docs/architecture/domain-model.md``). No backfill: every existing user
starts with no profile, which narrows nothing.

  - ``security_profiles`` — name (unique ignoring case and surrounding
    whitespace, ``ix_security_profiles_name_lower_unique``, the
    ``personas.name`` shape from 0099), description, and a chat policy
    mirroring ``role_chat_policies``' columns plus ``chat_policy_override``
    (false = inherit the workspace default in ``system_config``).
  - ``security_profile_servers`` (profile, mcp_server, effect),
    ``security_profile_tools`` (profile, mcp_server, mcp_tool, effect),
    ``security_profile_skills`` (profile, skill, effect) — ``effect`` is
    ``allow | deny`` (``ProfileEffect``), one entry per target per profile
    (UNIQUE), every FK ``ON DELETE CASCADE``.
  - ``users.security_profile_id`` — nullable, ``ON DELETE SET NULL``,
    indexed (the profile list's user count and the delete path).
  - ``ck_audit_admin_actions_action_type`` gains
    ``security_profile_created``/``_updated``/``_deleted`` and
    ``user_security_profile_changed``.

Reversible: downgrade drops the column and the four tables and restores the
pre-0105 CHECK. A downgrade with one of the new audit rows present fails on
the restored CHECK — audit is append-only, so those rows are never deleted
to make room.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0105"
down_revision = "0104"
branch_labels = None
depends_on = None

_PROFILES = "security_profiles"
_SERVERS = "security_profile_servers"
_TOOLS = "security_profile_tools"
_SKILLS = "security_profile_skills"
_USERS = "users"
_USERS_FK = "fk_users_security_profile_id"
_USERS_IX = "ix_users_security_profile_id"
_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"
_EFFECT_CHECK = "effect IN ('allow', 'deny')"

# Full set as of migration 0104 (the last migration to touch this CHECK).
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
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + (
    "security_profile_created",
    "security_profile_updated",
    "security_profile_deleted",
    "user_security_profile_changed",
)


def _check_expr(values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"action_type IN ({quoted})"


def _id() -> sa.Column:
    return sa.Column("id", UUID(as_uuid=True), primary_key=True)


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")
    )


def _profile_fk() -> sa.Column:
    return sa.Column(
        "profile_id",
        UUID(as_uuid=True),
        sa.ForeignKey("security_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )


def _server_fk() -> sa.Column:
    return sa.Column(
        "mcp_server_id",
        UUID(as_uuid=True),
        sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
        nullable=False,
    )


def upgrade() -> None:
    op.create_table(
        _PROFILES,
        _id(),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column(
            "chat_policy_override", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "chat_policy_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column("chat_policy_whitelist", sa.Text(), nullable=True),
        sa.Column("chat_policy_blacklist", sa.Text(), nullable=True),
        sa.Column("chat_policy_refusal_message", sa.Text(), nullable=True),
        _created_at(),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "ix_security_profiles_name_lower_unique",
        _PROFILES,
        [sa.text("lower(btrim(name))")],
        unique=True,
    )

    op.create_table(
        _SERVERS,
        _id(),
        _profile_fk(),
        _server_fk(),
        sa.Column("effect", sa.Text(), nullable=False),
        _created_at(),
        sa.CheckConstraint(_EFFECT_CHECK, name="ck_security_profile_servers_effect"),
        sa.UniqueConstraint(
            "profile_id", "mcp_server_id", name="uq_security_profile_servers_profile_server"
        ),
    )
    op.create_table(
        _TOOLS,
        _id(),
        _profile_fk(),
        _server_fk(),
        sa.Column("mcp_tool", sa.Text(), nullable=False),
        sa.Column("effect", sa.Text(), nullable=False),
        _created_at(),
        sa.CheckConstraint(_EFFECT_CHECK, name="ck_security_profile_tools_effect"),
        sa.UniqueConstraint(
            "profile_id",
            "mcp_server_id",
            "mcp_tool",
            name="uq_security_profile_tools_profile_server_tool",
        ),
    )
    op.create_table(
        _SKILLS,
        _id(),
        _profile_fk(),
        sa.Column(
            "skill_id",
            UUID(as_uuid=True),
            sa.ForeignKey("skills.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("effect", sa.Text(), nullable=False),
        _created_at(),
        sa.CheckConstraint(_EFFECT_CHECK, name="ck_security_profile_skills_effect"),
        sa.UniqueConstraint(
            "profile_id", "skill_id", name="uq_security_profile_skills_profile_skill"
        ),
    )

    op.add_column(_USERS, sa.Column("security_profile_id", UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        _USERS_FK, _USERS, _PROFILES, ["security_profile_id"], ["id"], ondelete="SET NULL"
    )
    op.create_index(_USERS_IX, _USERS, ["security_profile_id"])

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, _check_expr(_ACTION_VALUES_NEW))


def downgrade() -> None:
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, _check_expr(_ACTION_VALUES_OLD))

    op.drop_index(_USERS_IX, table_name=_USERS)
    op.drop_constraint(_USERS_FK, _USERS, type_="foreignkey")
    op.drop_column(_USERS, "security_profile_id")

    op.drop_table(_SKILLS)
    op.drop_table(_TOOLS)
    op.drop_table(_SERVERS)
    op.drop_index("ix_security_profiles_name_lower_unique", table_name=_PROFILES)
    op.drop_table(_PROFILES)
