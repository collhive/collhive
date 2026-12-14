"""Drop the dead argument_schema column from skills.

Nothing in the agent code reads this column; it is absent from every Skill
Pydantic schema (SkillCreate/Patch/Response).  Tool parameter metadata is
now resolved live at skill-selection time via the tool resolver.

Revision ID: 0037
Revises: 0036
Create Date: 2026-06-09

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("skills", "argument_schema")


def downgrade() -> None:
    op.add_column(
        "skills",
        sa.Column(
            "argument_schema",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
