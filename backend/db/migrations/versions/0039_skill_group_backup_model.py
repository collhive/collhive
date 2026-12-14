"""Add subagent_backup_model_id to skill_groups.

Each skill group gains an optional backup model for its skill-selection LLM call.
When set, the group's selection call falls back to this model after the primary
model fails (mirrors supervisor_backup_model_id semantics).

Revision ID: 0039
Revises: 0038
Create Date: 2026-06-10

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "skill_groups",
        sa.Column(
            "subagent_backup_model_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("skill_groups", "subagent_backup_model_id")
