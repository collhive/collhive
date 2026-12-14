"""Model chains: model_chains + model_chain_members.

Revision ID: 0123
Revises: 0122
Create Date: 2026-10-06

every model setting gets a primary model plus an ordered
backup list whose entries are each a single model or a NAMED CHAIN. This
slice adds the chains themselves (defined on Admin → Providers → Chains);
a later change adds the per-owner backup-list tables that reference them.

- ``model_chains (id, name, created_at, updated_at)`` — the name is unique
  ignoring case and surrounding whitespace
  (``ix_model_chains_name_lower_unique``, the ``personas.name`` /
  ``security_profiles.name`` shape).
- ``model_chain_members (chain_id, model_id, position)`` — a chain holds
  models only, never chains. PRIMARY KEY (chain_id, model_id) (a model
  appears once per chain), UNIQUE (chain_id, position), ``position >= 0``.
  Both FKs ``ON DELETE CASCADE``: deleting a chain drops its members, and
  deleting a model — directly or with its provider — removes it from every
  chain (the services record which chains lost a
  member in their audit rows).
- ``ck_audit_admin_actions_action_type`` gains ``model_chain_created`` /
  ``model_chain_updated`` / ``model_chain_deleted`` (mirrors
  ``AdminActionType`` in ``backend/db/constants.py``).

Downgrade drops both tables and restores the previous action-type CHECK
``NOT VALID`` (the 0114 / 0120 precedent): ``audit_admin_actions`` is
append-only, so a ``model_chain_*`` row written while 0123 was applied can
never be removed — existing rows stay, only new ones are checked.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0123"
down_revision = "0122"
branch_labels = None
depends_on = None

_CHAINS = "model_chains"
_MEMBERS = "model_chain_members"
_NAME_INDEX = "ix_model_chains_name_lower_unique"
_MEMBER_MODEL_INDEX = "ix_model_chain_members_model_id"

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"
# Frozen as literals (the 0120 set — nothing in 0121/0122 changed it), never
# imported from ``AdminActionType``: a later change to the enum must arrive
# through its own migration.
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
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + (
    "model_chain_created",
    "model_chain_updated",
    "model_chain_deleted",
)


def _check_expr(values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"action_type IN ({quoted})"


def upgrade() -> None:
    op.create_table(
        _CHAINS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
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
    op.create_index(_NAME_INDEX, _CHAINS, [sa.text("lower(btrim(name))")], unique=True)

    op.create_table(
        _MEMBERS,
        sa.Column(
            "chain_id",
            UUID(as_uuid=True),
            sa.ForeignKey(f"{_CHAINS}.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "model_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.UniqueConstraint("chain_id", "position", name="uq_model_chain_members_chain_position"),
        sa.CheckConstraint("position >= 0", name="ck_model_chain_members_position"),
    )
    op.create_index(_MEMBER_MODEL_INDEX, _MEMBERS, ["model_id"])

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, _check_expr(_ACTION_VALUES_NEW))


def downgrade() -> None:
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    # NOT VALID: existing (append-only) model_chain_* audit rows survive; new
    # rows are checked against the old set.
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _check_expr(_ACTION_VALUES_OLD),
        postgresql_not_valid=True,
    )

    op.drop_index(_MEMBER_MODEL_INDEX, table_name=_MEMBERS)
    op.drop_table(_MEMBERS)
    op.drop_index(_NAME_INDEX, table_name=_CHAINS)
    op.drop_table(_CHAINS)
