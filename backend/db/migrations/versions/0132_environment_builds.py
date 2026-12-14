"""Environment image builds and tests.

Revision ID: 0132
Revises: 0131
Create Date: 2026-10-13

- ``environment_builds``: one row per image build job of an execution
  environment — ``environment_id`` (FK ``execution_environments`` CASCADE),
  ``image_hash`` (sha256 hex of the base image plus the sorted packages),
  the ``base_image`` / ``packages`` built (frozen at queue time),
  ``status`` (``queued | running | succeeded | failed``), the bounded
  ``log_tail``, ``error``, the built ``image_id``, ``requested_by`` (FK
  ``users`` SET NULL), ``created_at`` / ``started_at`` / ``heartbeat_at`` /
  ``finished_at``, and ``image_removed_at`` (stamped once the image was
  removed after a newer one succeeded). At most one queued-or-running build
  per (environment, image hash): a partial unique index.
- ``environment_tests``: the test button's health log — one row per
  test run, ``environment_id`` (FK CASCADE), ``status`` (``queued | running
  | passed | failed``), the ``image_hash`` and ``definition_fingerprint``
  tested, ``build_id`` (FK ``environment_builds`` SET NULL), the per-check
  ``results`` (JSONB), ``error``, ``requested_by`` (FK ``users`` SET NULL)
  and the job timestamps. At most one queued-or-running test per
  environment: a partial unique index.
- ``ck_audit_admin_actions_action_type`` gains
  ``execution_environment_build_requested`` and
  ``execution_environment_test_requested``.

Downgrade drops both tables; existing build/test-requested audit rows
survive (the old CHECK comes back NOT VALID).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

revision = "0132"
down_revision = "0131"
branch_labels = None
depends_on = None

_BUILDS = "environment_builds"
_TESTS = "environment_tests"
# Frozen as literals: a migration states the schema as it was decided.
_BUILD_STATUSES = ("queued", "running", "succeeded", "failed")
_TEST_STATUSES = ("queued", "running", "passed", "failed")

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"
# The 0130 set (0131 did not change it).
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
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + (
    "execution_environment_build_requested",
    "execution_environment_test_requested",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(f'{v!r}' for v in values)})"


def _timestamp(name: str, *, nullable: bool = True) -> sa.Column:
    if nullable:
        return sa.Column(name, sa.TIMESTAMP(timezone=True), nullable=True)
    # clock_timestamp(): jobs queued in one transaction still get distinct,
    # ordered times (the queue is claimed oldest first).
    return sa.Column(
        name,
        sa.TIMESTAMP(timezone=True),
        nullable=False,
        server_default=sa.text("clock_timestamp()"),
    )


def upgrade() -> None:
    op.create_table(
        _BUILDS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "environment_id",
            UUID(as_uuid=True),
            sa.ForeignKey("execution_environments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("image_hash", sa.Text(), nullable=False),
        sa.Column("base_image", sa.Text(), nullable=False),
        sa.Column("packages", ARRAY(sa.Text()), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="queued"),
        sa.Column("log_tail", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("image_id", sa.Text(), nullable=True),
        sa.Column(
            "requested_by",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        _timestamp("created_at", nullable=False),
        _timestamp("started_at"),
        _timestamp("heartbeat_at"),
        _timestamp("finished_at"),
        _timestamp("image_removed_at"),
        sa.CheckConstraint(_in("status", _BUILD_STATUSES), name="ck_environment_builds_status"),
        sa.CheckConstraint(
            "image_hash ~ '^[a-f0-9]{64}$'", name="ck_environment_builds_image_hash"
        ),
        sa.CheckConstraint(
            "(status IN ('queued', 'running')) = (finished_at IS NULL)",
            name="ck_environment_builds_finished",
        ),
    )
    op.create_index(
        "uq_environment_builds_active",
        _BUILDS,
        ["environment_id", "image_hash"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_index("ix_environment_builds_environment", _BUILDS, ["environment_id", "created_at"])
    op.create_index(
        "ix_environment_builds_queued",
        _BUILDS,
        ["created_at"],
        postgresql_where=sa.text("status = 'queued'"),
    )

    op.create_table(
        _TESTS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "environment_id",
            UUID(as_uuid=True),
            sa.ForeignKey("execution_environments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.Text(), nullable=False, server_default="queued"),
        sa.Column("image_hash", sa.Text(), nullable=True),
        sa.Column("definition_fingerprint", sa.Text(), nullable=True),
        sa.Column(
            "build_id",
            UUID(as_uuid=True),
            sa.ForeignKey("environment_builds.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("results", JSONB(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "requested_by",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        _timestamp("created_at", nullable=False),
        _timestamp("started_at"),
        _timestamp("heartbeat_at"),
        _timestamp("finished_at"),
        sa.CheckConstraint(_in("status", _TEST_STATUSES), name="ck_environment_tests_status"),
        sa.CheckConstraint(
            "(status IN ('queued', 'running')) = (finished_at IS NULL)",
            name="ck_environment_tests_finished",
        ),
    )
    op.create_index(
        "uq_environment_tests_active",
        _TESTS,
        ["environment_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_index("ix_environment_tests_environment", _TESTS, ["environment_id", "created_at"])
    op.create_index(
        "ix_environment_tests_queued",
        _TESTS,
        ["created_at"],
        postgresql_where=sa.text("status = 'queued'"),
    )

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT, _ACTION_TABLE, _in("action_type", _ACTION_VALUES_NEW)
    )


def downgrade() -> None:
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    # NOT VALID: existing (append-only) build-requested rows survive; new
    # rows are checked against the old set.
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _in("action_type", _ACTION_VALUES_OLD),
        postgresql_not_valid=True,
    )
    op.drop_table(_TESTS)
    op.drop_table(_BUILDS)
