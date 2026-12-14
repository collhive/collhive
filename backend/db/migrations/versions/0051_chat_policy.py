"""Add chat policy guardrails: global defaults on system_config + per-role override table.

Revision ID: 0051
Revises: 0050
Create Date: 2026-06-29

Changes:
  1. Adds five columns to ``system_config`` (single-row global config):
     - ``guard_model_id UUID NULL`` FK → ``llm_models.id`` ON DELETE SET NULL — the
       LLM used to evaluate messages against the chat policy (mirrors the existing
       ``supervisor_backup_model_id`` pattern).
     - ``chat_policy_enabled BOOLEAN NOT NULL DEFAULT false`` — master switch; when
       false, no policy check is performed regardless of per-role rows.
     - ``chat_policy_whitelist TEXT NULL`` — admin-authored description of allowed
       topics; NULL = no whitelist constraint.
     - ``chat_policy_blacklist TEXT NULL`` — admin-authored description of forbidden
       topics; NULL = no blacklist constraint.
     - ``chat_policy_refusal_message TEXT NULL`` — message returned to the user when
       the guard model blocks a turn; NULL = use the hardcoded default.

  2. Creates the ``role_chat_policies`` table — one row per role that needs a custom
     policy (non-additive override of the global defaults):
     - ``id UUID PK``
     - ``role_id UUID NOT NULL UNIQUE`` FK → ``roles.id`` ON DELETE CASCADE (UNIQUE
       enforces one policy row per role)
     - ``enabled BOOLEAN NOT NULL DEFAULT false``
     - ``whitelist TEXT NULL``, ``blacklist TEXT NULL``, ``refusal_message TEXT NULL``
     - ``created_at / updated_at TIMESTAMPTZ``

  Resolution semantics (not yet implemented):
    A role WITH a ``role_chat_policies`` row uses that row exclusively (so
    ``enabled=false`` exempts the role even when the global default is on).
    A role with NO row inherits ``system_config.chat_policy_*``.
    Resolution is replace-at-policy-level, not additive merge.

  Reversible: downgrade drops the table and the five system_config columns.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0051"
down_revision = "0050"
branch_labels = None
depends_on = None

_SYSTEM_CONFIG = "system_config"
_ROLE_CHAT_POLICIES = "role_chat_policies"


def upgrade() -> None:
    # 1. Add chat-policy columns to system_config.
    op.add_column(
        _SYSTEM_CONFIG,
        sa.Column(
            "guard_model_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        _SYSTEM_CONFIG,
        sa.Column(
            "chat_policy_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        _SYSTEM_CONFIG,
        sa.Column("chat_policy_whitelist", sa.Text(), nullable=True),
    )
    op.add_column(
        _SYSTEM_CONFIG,
        sa.Column("chat_policy_blacklist", sa.Text(), nullable=True),
    )
    op.add_column(
        _SYSTEM_CONFIG,
        sa.Column("chat_policy_refusal_message", sa.Text(), nullable=True),
    )

    # 2. Create the per-role chat policy override table.
    op.create_table(
        _ROLE_CHAT_POLICIES,
        sa.Column(
            "id",
            UUID(as_uuid=True),
            primary_key=True,
        ),
        sa.Column(
            "role_id",
            UUID(as_uuid=True),
            sa.ForeignKey("roles.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("whitelist", sa.Text(), nullable=True),
        sa.Column("blacklist", sa.Text(), nullable=True),
        sa.Column("refusal_message", sa.Text(), nullable=True),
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


def downgrade() -> None:
    # 2. Drop the per-role override table.
    op.drop_table(_ROLE_CHAT_POLICIES)

    # 1. Drop the system_config additions (reverse order).
    op.drop_column(_SYSTEM_CONFIG, "chat_policy_refusal_message")
    op.drop_column(_SYSTEM_CONFIG, "chat_policy_blacklist")
    op.drop_column(_SYSTEM_CONFIG, "chat_policy_whitelist")
    op.drop_column(_SYSTEM_CONFIG, "chat_policy_enabled")
    op.drop_column(_SYSTEM_CONFIG, "guard_model_id")
