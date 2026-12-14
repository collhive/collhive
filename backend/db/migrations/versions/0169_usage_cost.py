"""Usage per answer: the user's visibility setting and the cost snapshot.

Revision ID: 0169
Revises: 0168
Create Date: 2026-10-29

show the tokens and the estimated cost of each answer, per
conversation and per user. Three changes, all additive:

- ``users.usage_visibility TEXT NOT NULL DEFAULT 'none'`` with a CHECK against
  ``UsageVisibility`` (``none | tokens | tokens_and_cost``): what an employee
  is shown of their own answers' usage. Set per user by an admin (Admin >
  Users > Advanced settings); a user holding the DEBUG grant sees everything
  regardless. Every existing user is ``none``.
- ``audit_tool_calls`` gains the cost snapshot, written in the SAME INSERT as
  the row (the table is append-only): ``cost_usd NUMERIC(18, 8)`` (the total
  of the priced calls), ``cost_partial BOOLEAN`` (some call had no price or
  unmeasured usage) and ``cost_details JSONB`` (one entry per counted call
  with its model, tokens and cost). All NULL on a row written before this
  migration: its prices are unknown, so nothing is backfilled and such a row
  counts as partial in every total.
- ``audit_tool_calls.continues_audit_event_id UUID`` (indexed, no FK so a
  deleted row cannot cascade into the append-only table): set on the row a
  Continue of a cut-off answer writes, to the answer's FIRST audit row (the
  one the message keeps), so the answer's usage sums the first turn and every
  Continue - chained ones included. NULL on every other row.
- ``ck_audit_admin_actions_action_type`` gains ``user_usage_visibility_changed``
  (mirrors ``AdminActionType``), the row ``set_usage_visibility`` writes.

Downgrade drops the three audit columns and the user column, and restores the
previous action-type CHECK ``NOT VALID`` (the 0120 / 0140 precedent): the
audit table is append-only, so a ``user_usage_visibility_changed`` row written
while 0169 was applied can never be removed.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB

revision = "0169"
down_revision = "0168"
branch_labels = None
depends_on = None

_USERS = "users"
_VISIBILITY_COLUMN = "usage_visibility"
_VISIBILITY_CHECK = "ck_users_usage_visibility"
# Frozen as literals, never imported from ``UsageVisibility``: a later change
# to the enum must arrive through its own migration.
_VISIBILITY_VALUES = ("none", "tokens", "tokens_and_cost")

_AUDIT = "audit_tool_calls"
_AUDIT_COLUMNS = ("cost_usd", "cost_partial", "cost_details", "continues_audit_event_id")
_CONTINUES_INDEX = "ix_audit_tool_calls_continues_audit_event_id"

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"
# The 0149 set - nothing between 0149 and 0168 changed it.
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
    "execution_environment_build_requested",
    "execution_environment_test_requested",
    "environment_session_stopped",
    "builtin_tool_settings_updated",
    "environment_helper_deleted",
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + ("user_usage_visibility_changed",)


def _in(column: str, values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({quoted})"


def upgrade() -> None:
    op.add_column(
        _USERS,
        sa.Column(
            _VISIBILITY_COLUMN,
            sa.Text(),
            nullable=False,
            server_default=sa.text("'none'"),
        ),
    )
    op.create_check_constraint(
        _VISIBILITY_CHECK, _USERS, _in(_VISIBILITY_COLUMN, _VISIBILITY_VALUES)
    )

    op.add_column(_AUDIT, sa.Column("cost_usd", sa.Numeric(18, 8), nullable=True))
    op.add_column(_AUDIT, sa.Column("cost_partial", sa.Boolean(), nullable=True))
    op.add_column(_AUDIT, sa.Column("cost_details", JSONB(), nullable=True))
    op.add_column(_AUDIT, sa.Column("continues_audit_event_id", postgresql.UUID(as_uuid=True)))
    op.create_index(_CONTINUES_INDEX, _AUDIT, ["continues_audit_event_id"])

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT, _ACTION_TABLE, _in("action_type", _ACTION_VALUES_NEW)
    )


def downgrade() -> None:
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    # NOT VALID: existing (append-only) user_usage_visibility_changed rows
    # survive; new rows are checked against the old set.
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _in("action_type", _ACTION_VALUES_OLD),
        postgresql_not_valid=True,
    )

    op.drop_index(_CONTINUES_INDEX, table_name=_AUDIT)
    for column in reversed(_AUDIT_COLUMNS):
        op.drop_column(_AUDIT, column)

    op.drop_constraint(_VISIBILITY_CHECK, _USERS, type_="check")
    op.drop_column(_USERS, _VISIBILITY_COLUMN)
