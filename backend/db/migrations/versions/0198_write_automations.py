"""Write automations: approvals per instance step, the workspace switch.

Revision ID: 0198
Revises: 0197
Create Date: 2026-11-24

Decisions 2026-11-20 and 2026-11-24: an AI step of an employee's own automation may
call a write tool once its owner approved that tool for that step; the workspace can turn
every automation back to read-only.

* ``automation_step_tool_approvals`` is keyed by the INSTANCE step
  (``automation_instance_steps.id``, FK CASCADE) instead of the blueprint step, so each
  enabler of a template can later hold their own. Existing rows move to the owner's
  instance step of that step; an own automation has exactly one instance, and the migration
  refuses (raises) if a row cannot be placed on exactly one instance step.
* ``system_config.automations_allow_writes`` (BOOL NOT NULL, default true): off makes every
  automation read-only again, approvals kept but inert.
* ``system_config.automation_approvals_backfilled_at`` (TIMESTAMPTZ, NULL): the marker of the
  one-time upgrade backfill. A personal-skill step ran write tools unapproved before this
  migration; the boot step ``backend.services.automation_approval_backfill`` gives each such
  step an approval for every write tool it could call, using the real classification code
  (it needs the tool manifests and the owner's profile, which SQL cannot compute), then sets
  this marker.

Downgrade: the approvals go back to the blueprint step key (a row whose instance step has no
step is impossible: ``step_id`` is NOT NULL there), then both ``system_config`` columns are
dropped. Approvals the backfill wrote stay as ordinary rows.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0198"
down_revision = "0197"
branch_labels = None
depends_on = None

_TABLE = "automation_step_tool_approvals"
_PK = "automation_step_tool_approvals_pkey"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(
            "instance_step_id",
            UUID(as_uuid=True),
            sa.ForeignKey("automation_instance_steps.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    # An own automation has exactly one instance (its owner's); a step therefore has exactly
    # one instance-step row. Anything else cannot be placed, and guessing would approve a
    # tool for the wrong person - refuse the migration instead.
    op.execute(
        """
        UPDATE automation_step_tool_approvals a
        SET instance_step_id = ais.id
        FROM automation_instance_steps ais
        WHERE ais.step_id = a.step_id
          AND 1 = (
              SELECT count(*) FROM automation_instance_steps x WHERE x.step_id = a.step_id
          )
        """
    )
    unplaced = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT count(*) FROM automation_step_tool_approvals WHERE instance_step_id IS NULL"
            )
        )
        .scalar_one()
    )
    if unplaced:
        raise RuntimeError(
            f"{unplaced} tool approval row(s) do not map to exactly one instance step; "
            "refusing to migrate."
        )
    op.drop_constraint(_PK, _TABLE, type_="primary")
    op.drop_column(_TABLE, "step_id")
    op.alter_column(_TABLE, "instance_step_id", nullable=False)
    op.create_primary_key(_PK, _TABLE, ["instance_step_id", "mcp_server_id", "mcp_tool"])

    op.add_column(
        "system_config",
        sa.Column(
            "automations_allow_writes",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "system_config",
        sa.Column("automation_approvals_backfilled_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("system_config", "automation_approvals_backfilled_at")
    op.drop_column("system_config", "automations_allow_writes")

    op.add_column(
        _TABLE,
        sa.Column(
            "step_id",
            UUID(as_uuid=True),
            sa.ForeignKey("automation_steps.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.execute(
        """
        UPDATE automation_step_tool_approvals a
        SET step_id = ais.step_id
        FROM automation_instance_steps ais
        WHERE ais.id = a.instance_step_id
        """
    )
    # Two instances of one step (an enabled template) collapse onto one blueprint-step key:
    # keep one row per (step, server, tool), the earliest approval.
    op.execute(
        """
        DELETE FROM automation_step_tool_approvals a
        USING automation_step_tool_approvals b
        WHERE a.step_id = b.step_id AND a.mcp_server_id = b.mcp_server_id
          AND a.mcp_tool = b.mcp_tool
          AND (a.approved_at, a.instance_step_id) > (b.approved_at, b.instance_step_id)
        """
    )
    op.drop_constraint(_PK, _TABLE, type_="primary")
    op.drop_column(_TABLE, "instance_step_id")
    op.alter_column(_TABLE, "step_id", nullable=False)
    op.create_primary_key(_PK, _TABLE, ["step_id", "mcp_server_id", "mcp_tool"])
