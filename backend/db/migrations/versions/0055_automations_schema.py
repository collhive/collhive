"""Automations schema.

Revision ID: 0055
Revises: 0054
Create Date: 2026-07-02

Changes:
  1. Creates ``automation_blocks`` — admin-authored parameterised block templates
     (triggers, conditions, actions).

  2. Creates ``automations`` — user-owned automation compositions.

  3. Creates ``automation_steps`` — individual steps within an automation that
     reference a block and carry user-supplied parameters.

Note: ``audit_trace_events.actor`` is intentionally left as unconstrained free
text. The runner writes ``actor='automation'`` (see the ``TraceActor`` enum in
db/constants.py), but no DB CHECK is added — the actor column already carries
values beyond a small fixed set (e.g. ``identity``) and is passed through freely
in agents/llm.py, so a CHECK would risk rejecting legitimate trace writes.

Reversible: downgrade drops the three tables.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0055"
down_revision = "0054"
branch_labels = None
depends_on = None

# ---------------------------------------------------------------------------
# Upgrade / downgrade
# ---------------------------------------------------------------------------


def upgrade() -> None:
    # ------------------------------------------------------------------
    # 1. automation_blocks (admin-authored block library)
    # ------------------------------------------------------------------
    op.create_table(
        "automation_blocks",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("subtype", sa.Text, nullable=False),
        sa.Column("display_name", sa.Text, nullable=False),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column(
            "config",
            JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "parameter_schema",
            JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("max_autonomy", sa.Text, nullable=True),
        sa.Column(
            "caps",
            JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "enabled",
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
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "kind IN ('trigger', 'condition', 'action')",
            name="ck_automation_blocks_kind",
        ),
        sa.CheckConstraint(
            "max_autonomy IS NULL OR max_autonomy IN ('read_only')",
            name="ck_automation_blocks_max_autonomy",
        ),
    )

    # ------------------------------------------------------------------
    # 2. automations (user-owned automation compositions)
    # ------------------------------------------------------------------
    op.create_table(
        "automations",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("display_name", sa.Text, nullable=False),
        sa.Column(
            "enabled",
            sa.Boolean,
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "status",
            sa.Text,
            nullable=False,
            server_default=sa.text("'active'"),
        ),
        sa.Column("next_run_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("last_run_at", sa.TIMESTAMP(timezone=True), nullable=True),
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
        sa.CheckConstraint(
            "status IN ('active', 'paused_reconsent', 'error', 'disabled')",
            name="ck_automations_status",
        ),
    )
    op.create_index("ix_automations_user_id", "automations", ["user_id"])
    op.create_index("ix_automations_next_run_at", "automations", ["next_run_at"])

    # ------------------------------------------------------------------
    # 3. automation_steps (steps within an automation)
    # ------------------------------------------------------------------
    op.create_table(
        "automation_steps",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "automation_id",
            UUID(as_uuid=True),
            sa.ForeignKey("automations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "block_id",
            UUID(as_uuid=True),
            sa.ForeignKey("automation_blocks.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("role", sa.Text, nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column(
            "params",
            JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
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
        sa.CheckConstraint(
            "role IN ('trigger', 'condition', 'action')",
            name="ck_automation_steps_role",
        ),
    )
    op.create_index("ix_automation_steps_automation_id", "automation_steps", ["automation_id"])


def downgrade() -> None:
    # Reverse order.

    # 3. Drop automation_steps (must come before blocks — FK RESTRICT).
    op.drop_index("ix_automation_steps_automation_id", table_name="automation_steps")
    op.drop_table("automation_steps")

    # 2. Drop automations.
    op.drop_index("ix_automations_next_run_at", table_name="automations")
    op.drop_index("ix_automations_user_id", table_name="automations")
    op.drop_table("automations")

    # 1. Drop automation_blocks.
    op.drop_table("automation_blocks")
