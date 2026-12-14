"""Retry or continue a failed automation run: run links, run state.

Revision ID: 0154
Revises: 0153
Create Date: 2026-10-22

- ``automation_runs.error_code`` TEXT NULL: the code a failed run ended with
  (a key of ``backend.constants.ERROR_CODE_RETRYABLE``); what Retry and
  Continue decide by. NULL on every existing row.
- ``automation_runs.retry_of_run_id`` / ``continue_of_run_id`` UUID NULL, FK to
  ``automation_runs.id`` ON DELETE SET NULL: a run started by Retry or Continue
  of an earlier failed run. ``ck_automation_runs_one_rerun_link``: at most one.
- ``automation_run_states``: one row per failed retryable run, holding what
  Retry and Continue need, every blob encrypted with the automation owner's
  key (the webhook request that started the run, the finished steps' outputs,
  the failed AI step's resume record, the writes the run made), plus the
  graph fingerprint Continue compares. ON DELETE CASCADE from the run; purged
  by the housekeeping reaper after seven days.

Downgrade: drops the table (the stored states are lost), the check and the
three columns.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0154"
down_revision = "0153"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("automation_runs", sa.Column("error_code", sa.Text(), nullable=True))
    for col in ("retry_of_run_id", "continue_of_run_id"):
        op.add_column(
            "automation_runs",
            sa.Column(
                col,
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey(
                    "automation_runs.id", ondelete="SET NULL", name=f"fk_automation_runs_{col}"
                ),
                nullable=True,
            ),
        )
    op.create_check_constraint(
        "ck_automation_runs_one_rerun_link",
        "automation_runs",
        "NOT (retry_of_run_id IS NOT NULL AND continue_of_run_id IS NOT NULL)",
    )
    op.create_table(
        "automation_run_states",
        sa.Column(
            "run_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("automation_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("trigger_step_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("input_context", sa.LargeBinary(), nullable=True),
        sa.Column("step_outputs", sa.LargeBinary(), nullable=True),
        sa.Column("failed_step_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("failed_step", sa.LargeBinary(), nullable=True),
        sa.Column("failed_persona_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("writes", sa.LargeBinary(), nullable=True),
        sa.Column("wrote", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("graph_fingerprint", sa.Text(), nullable=False),
        sa.Column(
            "stored_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index("ix_automations_run_states_stored_at", "automation_run_states", ["stored_at"])


def downgrade() -> None:
    op.drop_index("ix_automations_run_states_stored_at", table_name="automation_run_states")
    op.drop_table("automation_run_states")
    op.drop_constraint("ck_automation_runs_one_rerun_link", "automation_runs", type_="check")
    op.drop_column("automation_runs", "continue_of_run_id")
    op.drop_column("automation_runs", "retry_of_run_id")
    op.drop_column("automation_runs", "error_code")
