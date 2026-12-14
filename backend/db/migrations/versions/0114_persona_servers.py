"""persona_servers: personas attach MCP servers and tools.

Revision ID: 0114
Revises: 0113
Create Date: 2026-10-02

Decision (maintainer, 2026-10-02): a persona is a prompt, a model
and the MCP servers/tools attached to it; a skill becomes an explicit
procedure the employee invokes. This is additive — this table is stored and
shown, nothing dispatches on it yet.

  - ``persona_servers``: ``persona_id`` FK -> ``personas`` ON DELETE
    CASCADE, ``mcp_server_id`` FK -> ``mcp_servers`` ON DELETE CASCADE,
    ``tool_names TEXT[] NULL``, ``created_at``; PK ``(persona_id,
    mcp_server_id)``; ``ix_persona_servers_mcp_server_id`` for the per-server
    reads (the MCP Servers page's "Used by" and persona count).
  - ``tool_names IS NULL`` = every tool the server's manifest publishes,
    following the manifest; a list = exactly those names,
    strict against manifest drift. An empty list is never stored:
    ``ck_persona_servers_tool_names_not_empty`` (detach instead).
  - Backfill: for every persona, the distinct ``(mcp_server_id, mcp_tool)``
    pairs of the skills it offers (``persona_skills`` -> ``skill_tools``,
    enabled or not — the skill's own ``enabled`` keeps gating it),
    grouped by server, written as EXPLICIT sorted ``tool_names`` lists —
    never NULL: a backfilled persona attaches exactly what its skills
    reached, nothing more. ``ON CONFLICT DO NOTHING`` makes it idempotent.
  - ``ck_audit_admin_actions_action_type`` gains ``persona_server_attached``,
    ``persona_server_updated`` and ``persona_server_detached``.

Downgrade drops the table and restores the previous action-type CHECK
``NOT VALID``: ``audit_admin_actions`` is append-only, so a
``persona_server_*`` row written while 0114 was applied can never be
removed — a VALID re-add would fail on it and block the downgrade for good.
``NOT VALID`` keeps every existing row and checks only new ones, so after
the downgrade a ``persona_server_*`` action can no longer be written.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, UUID

revision = "0114"
down_revision = "0113"
branch_labels = None
depends_on = None

_TABLE = "persona_servers"
_SERVER_IX = "ix_persona_servers_mcp_server_id"
_NOT_EMPTY = "ck_persona_servers_tool_names_not_empty"

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"
# Frozen as literals (the 0105 set — nothing between 0105 and 0113 changed
# it), never imported from ``AdminActionType``: a later change to the enum
# must arrive through its own migration.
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
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + (
    "persona_server_attached",
    "persona_server_updated",
    "persona_server_detached",
)

# One row per (persona, server) its offered skills declare a tool on, the
# tool names deduplicated and sorted. ``array_agg`` over a non-empty group
# never yields NULL or an empty array.
_BACKFILL = f"""
INSERT INTO {_TABLE} (persona_id, mcp_server_id, tool_names)
SELECT ps.persona_id, st.mcp_server_id, array_agg(DISTINCT st.mcp_tool ORDER BY st.mcp_tool)
FROM persona_skills ps
JOIN skill_tools st ON st.skill_id = ps.skill_id
GROUP BY ps.persona_id, st.mcp_server_id
ON CONFLICT (persona_id, mcp_server_id) DO NOTHING
"""


def _check_expr(values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"action_type IN ({quoted})"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column(
            "persona_id",
            UUID(as_uuid=True),
            sa.ForeignKey("personas.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "mcp_server_id",
            UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tool_names", ARRAY(sa.Text), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("persona_id", "mcp_server_id"),
        sa.CheckConstraint(
            "tool_names IS NULL OR cardinality(tool_names) > 0",
            name=_NOT_EMPTY,
        ),
    )
    op.create_index(_SERVER_IX, _TABLE, ["mcp_server_id"])
    op.execute(_BACKFILL)

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, _check_expr(_ACTION_VALUES_NEW))


def downgrade() -> None:
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    # NOT VALID: existing (append-only) persona_server_* audit rows survive;
    # new rows are checked against the old set.
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _check_expr(_ACTION_VALUES_OLD),
        postgresql_not_valid=True,
    )

    op.drop_index(_SERVER_IX, table_name=_TABLE)
    op.drop_table(_TABLE)
