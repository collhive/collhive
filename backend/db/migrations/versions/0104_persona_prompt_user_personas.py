"""personas.prompt + user_personas.

Revision ID: 0104
Revises: 0103
Create Date: 2026-09-23

Additive only — the second slice of the target model
(``docs/architecture/domain-model.md``):

  - ``personas.prompt TEXT NOT NULL DEFAULT ''`` — the persona's own short
    framing text (tone, self-introduction, house rules). The group
    subagent's system prompt opens with it (then the skills'
    ``instructions`` then the fixed tool-use rules) — see
    ``backend.agents.groups.base.assemble_subagent_system_prompt``. ``''``
    is the "not set" state: the prompt falls back to the legacy framing
    sentence, byte-identical, so every existing persona keeps its prompt.
  - ``user_personas`` — which users are connected to which personas.
    ``UNIQUE(user_id, persona_id)`` (its index serves the user-side
    lookup), plus ``ix_user_personas_persona_id`` for the persona side
    (the admin list's connected-user count). Both FKs ``ON DELETE
    CASCADE``: deleting a persona disconnects everyone (no refusal),
    deleting a user drops their connections. Until access is re-keyed onto
    connections, a connection only widens which personas the employee
    picker SHOWS (union with today's grant-derived set) — it grants no
    routing or RBAC access.
  - ``ck_audit_admin_actions_action_type`` gains ``user_persona_connected``
    and ``user_persona_disconnected`` (mirrors 0098's pattern).

Reversible: downgrade drops the table and the column (their contents had
no legacy home) and restores the pre-0104 CHECK. A downgrade with a
``user_persona_*`` audit row present fails on the restored CHECK — audit is
append-only, so those rows are never deleted to make room.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0104"
down_revision = "0103"
branch_labels = None
depends_on = None

_PERSONAS = "personas"
_USER_PERSONAS = "user_personas"
_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"

# Full set as of migration 0098 (the last migration to touch this CHECK).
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
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + (
    "user_persona_connected",
    "user_persona_disconnected",
)


def _check_expr(values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"action_type IN ({quoted})"


def upgrade() -> None:
    op.add_column(
        _PERSONAS,
        sa.Column("prompt", sa.Text(), nullable=False, server_default=""),
    )

    op.create_table(
        _USER_PERSONAS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "persona_id",
            UUID(as_uuid=True),
            sa.ForeignKey("personas.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("user_id", "persona_id", name="uq_user_personas_user_persona"),
    )
    op.create_index("ix_user_personas_persona_id", _USER_PERSONAS, ["persona_id"])

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, _check_expr(_ACTION_VALUES_NEW))


def downgrade() -> None:
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, _check_expr(_ACTION_VALUES_OLD))

    op.drop_index("ix_user_personas_persona_id", table_name=_USER_PERSONAS)
    op.drop_table(_USER_PERSONAS)
    op.drop_column(_PERSONAS, "prompt")
