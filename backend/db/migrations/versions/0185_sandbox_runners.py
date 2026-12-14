"""Several sandbox runners.

Revision ID: 0185
Revises: 0184
Create Date: 2026-11-04

* ``sandbox_runners``: the runners CollHive can use. ``display_name`` (unique
  case-insensitively, the only name), ``base_url`` (<= 2048), ``token`` (pgcrypto BYTEA,
  write-only, nullable), ``tls_ca`` (PEM text, nullable), ``enabled``, ``is_default`` (a partial
  unique index: at most one default; a CHECK: the default is always enabled), the last health
  check (``checked_at``, ``check_ok``, ``check_error`` <= 500, ``reported_runner_id``) and
  created / updated with by whom (FK ``users`` SET NULL).
* ``execution_environments.runner_id`` and ``services.runner_id`` (FK ``sandbox_runners`` ON
  DELETE RESTRICT, nullable: NULL = the current default).
* ``environment_sessions.runner_id`` and ``service_containers.runner_id`` (FK SET NULL) and
  ``environment_builds.runner_id`` (FK CASCADE): the runner a live thing runs on. All start NULL.
  The migration cannot know a runner (the Default is seeded from ``SANDBOX_RUNNER_URL`` at
  boot), so the boot seed gives the existing NULL rows the seeded Default in the same transaction
  that creates it (``backend/services/sandbox_runners.py::seed_default_runner``); with no runner
  configured they stay NULL, meaning the implicit dev runner.
* ``system_config.sandbox_runner_seeded`` (bool, default false): the Default runner has been
  seeded from ``SANDBOX_RUNNER_URL``, or a first runner was created through the API. The env vars
  seed only while it is false AND the table is empty, so deleting the last runner is never undone
  by a reboot. Backfilled true for an install that already has runner rows.
* ``uq_environment_builds_active`` now includes ``runner_id`` (NULLS NOT DISTINCT): a record
  moved to another runner can have an active build on each.
* ``ck_audit_admin_actions_action_type`` gains the eight runner actions.

Downgrade refuses while more than one runner exists or any environment or service points at a
non-default runner (it could not be expressed afterwards); otherwise it drops the columns and
the table and restores the admin-action CHECK ``NOT VALID`` (the audit table is append-only -
the 0153 / 0165 / 0168 / 0175 / 0177 / 0179 / 0180 / 0181 / 0182 precedent). The action list is
frozen here as literals, never imported.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0185"
down_revision = "0184"
branch_labels = None
depends_on = None

_ADMIN_TABLE = "audit_admin_actions"
_ADMIN_CK = "ck_audit_admin_actions_action_type"

# The set 0182 left, frozen as literals, then this migration's additions.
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
    "service_tool_settings_updated",
    "service_tools_read",
    "service_session_ended",
)

_ADMIN_NEW = _ADMIN_OLD + (
    "sandbox_runner_created",
    "sandbox_runner_updated",
    "sandbox_runner_deleted",
    "sandbox_runner_token_set",
    "sandbox_runner_token_cleared",
    "sandbox_runner_default_changed",
    "environment_runner_changed",
    "service_runner_changed",
)

# (table, on delete)
_RUNNER_COLUMNS = (
    ("execution_environments", "RESTRICT"),
    ("services", "RESTRICT"),
    ("environment_sessions", "SET NULL"),
    ("service_containers", "SET NULL"),
    ("environment_builds", "CASCADE"),
)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.create_table(
        "sandbox_runners",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("token", sa.LargeBinary(), nullable=True),
        sa.Column("tls_ca", sa.Text(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("checked_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("check_ok", sa.Boolean(), nullable=True),
        sa.Column("check_error", sa.Text(), nullable=True),
        sa.Column("reported_runner_id", sa.Text(), nullable=True),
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
        sa.CheckConstraint("btrim(display_name) <> ''", name="ck_sandbox_runners_display_name"),
        sa.CheckConstraint("char_length(base_url) <= 2048", name="ck_sandbox_runners_base_url"),
        sa.CheckConstraint(
            "check_error IS NULL OR char_length(check_error) <= 500",
            name="ck_sandbox_runners_check_error",
        ),
        sa.CheckConstraint("NOT is_default OR enabled", name="ck_sandbox_runners_default_enabled"),
    )
    op.create_index(
        "ux_sandbox_runners_display_name_lower",
        "sandbox_runners",
        [sa.text("lower(display_name)")],
        unique=True,
    )
    op.create_index(
        "ux_sandbox_runners_default",
        "sandbox_runners",
        ["is_default"],
        unique=True,
        postgresql_where=sa.text("is_default"),
    )
    for table, on_delete in _RUNNER_COLUMNS:
        op.add_column(
            table,
            sa.Column(
                "runner_id",
                UUID(as_uuid=True),
                sa.ForeignKey("sandbox_runners.id", ondelete=on_delete),
                nullable=True,
            ),
        )
    op.add_column(
        "system_config",
        sa.Column("sandbox_runner_seeded", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.execute(
        "UPDATE system_config SET sandbox_runner_seeded = true "
        "WHERE EXISTS (SELECT 1 FROM sandbox_runners)"
    )
    op.create_index("ix_environment_builds_runner", "environment_builds", ["runner_id"])
    op.create_index("ix_environment_sessions_runner", "environment_sessions", ["runner_id"])
    op.create_index("ix_service_containers_runner", "service_containers", ["runner_id"])
    op.drop_index("uq_environment_builds_active", table_name="environment_builds")
    op.create_index(
        "uq_environment_builds_active",
        "environment_builds",
        ["environment_id", "image_hash", "runner_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
        postgresql_nulls_not_distinct=True,
    )
    op.drop_constraint(_ADMIN_CK, _ADMIN_TABLE, type_="check")
    op.create_check_constraint(_ADMIN_CK, _ADMIN_TABLE, _in_expr("action_type", _ADMIN_NEW))


def downgrade() -> None:
    bind = op.get_bind()
    count = bind.execute(sa.text("SELECT count(*) FROM sandbox_runners")).scalar_one()
    if count > 1:
        raise RuntimeError(
            "Cannot downgrade 0185 while more than one sandbox runner exists: delete the "
            "others first (only the one the old model can express, the default, may stay)."
        )
    pointing = bind.execute(
        sa.text(
            "SELECT (SELECT count(*) FROM execution_environments e "
            "        JOIN sandbox_runners r ON r.id = e.runner_id WHERE NOT r.is_default) + "
            "       (SELECT count(*) FROM services s "
            "        JOIN sandbox_runners r ON r.id = s.runner_id WHERE NOT r.is_default)"
        )
    ).scalar_one()
    if pointing:
        raise RuntimeError(
            "Cannot downgrade 0185 while an environment or service points at a runner that is "
            "not the default: move it to the default (or clear its runner) first."
        )
    op.drop_constraint(_ADMIN_CK, _ADMIN_TABLE, type_="check")
    op.create_check_constraint(
        _ADMIN_CK, _ADMIN_TABLE, _in_expr("action_type", _ADMIN_OLD), postgresql_not_valid=True
    )
    op.drop_index("uq_environment_builds_active", table_name="environment_builds")
    op.create_index(
        "uq_environment_builds_active",
        "environment_builds",
        ["environment_id", "image_hash"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.drop_column("system_config", "sandbox_runner_seeded")
    op.drop_index("ix_service_containers_runner", table_name="service_containers")
    op.drop_index("ix_environment_sessions_runner", table_name="environment_sessions")
    op.drop_index("ix_environment_builds_runner", table_name="environment_builds")
    for table, _on_delete in reversed(_RUNNER_COLUMNS):
        op.drop_column(table, "runner_id")
    op.drop_index("ux_sandbox_runners_default", table_name="sandbox_runners")
    op.drop_index("ux_sandbox_runners_display_name_lower", table_name="sandbox_runners")
    op.drop_table("sandbox_runners")
