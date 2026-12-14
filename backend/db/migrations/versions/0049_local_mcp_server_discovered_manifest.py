"""Add discovered_manifest, discovered_at, discovered_by_user_id to local_mcp_servers.

Revision ID: 0049
Revises: 0048
Create Date: 2026-06-25

Changes:
  1. ``local_mcp_servers.discovered_manifest JSONB NULL`` — relay-reported tool
     manifest pushed by the Electron client after spawning the local server.
  2. ``local_mcp_servers.discovered_at TIMESTAMPTZ NULL`` — when the manifest
     was last reported.
  3. ``local_mcp_servers.discovered_by_user_id UUID NULL FK → users.id
     ON DELETE SET NULL`` — which authenticated user submitted the report.
  4. ``ck_audit_admin_actions_action_type`` CHECK extended to include:
       - ``local_server_created``, ``local_server_updated``, ``local_server_deleted``
         (missed from migration 0045 — needed by the existing admin CRUD)
       - ``local_server_tools_promoted`` (new, for the promote-discovered endpoint)

``declared_manifest`` remains the authoritative source for tool resolution;
``discovered_manifest`` is a proposal pending admin promotion.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0049"
down_revision = "0048"
branch_labels = None
depends_on = None

_TABLE = "local_mcp_servers"

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"

# Action types present after migration 0042 + 0044 (role_* added in 0042,
# table renamed in 0044; local_server_* were added to the Python enum in 0045
# but never added to the DB CHECK — we add them here along with the new promote type).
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
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + (
    "local_server_created",
    "local_server_updated",
    "local_server_deleted",
    "local_server_tools_promoted",
)


def _check_expr(values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"action_type IN ({quoted})"


def upgrade() -> None:
    # 1–3. Add the three new columns to local_mcp_servers.
    op.add_column(
        _TABLE,
        sa.Column("discovered_manifest", postgresql.JSONB(), nullable=True),
    )
    op.add_column(
        _TABLE,
        sa.Column("discovered_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.add_column(
        _TABLE,
        sa.Column(
            "discovered_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )

    # 4. Extend AdminActionType CHECK.
    #    Adds local_server_created/updated/deleted (missed in 0045) +
    #    local_server_tools_promoted (new promote endpoint).
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _check_expr(_ACTION_VALUES_NEW),
    )


def downgrade() -> None:
    # 4. Restore the pre-0049 CHECK (without local_server_* values).
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _check_expr(_ACTION_VALUES_OLD),
    )

    # 3–1. Drop the three new columns.
    op.drop_column(_TABLE, "discovered_by_user_id")
    op.drop_column(_TABLE, "discovered_at")
    op.drop_column(_TABLE, "discovered_manifest")
