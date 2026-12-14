"""Security profiles restrict MCP servers and tools only.

Revision ID: 0109
Revises: 0108
Create Date: 2026-09-24

Decision (maintainer, 2026-09-24): a security profile
restricts MCP servers and tools, plus the chat policy — the skill-level
allow/deny lists are removed. What a user can reach at
the skill level is exactly what their personas offer; the profile narrows
only through the tools a skill's calls reach.

A separate revision rather than an amendment of 0108: 0108 is already
pushed and applied to working databases, and this change answers a
different decision.

Upgrade drops ``security_profile_skills`` (its rows are gone for good) and
``security_profiles.restrict_skills``. Downgrade recreates both EMPTY with
their 0105/0106 shape (``restrict_skills`` false everywhere).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0109"
down_revision = "0108"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_table("security_profile_skills")
    op.drop_column("security_profiles", "restrict_skills")


def downgrade() -> None:
    op.add_column(
        "security_profiles",
        sa.Column("restrict_skills", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.create_table(
        "security_profile_skills",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "profile_id",
            UUID(as_uuid=True),
            sa.ForeignKey("security_profiles.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "skill_id",
            UUID(as_uuid=True),
            sa.ForeignKey("skills.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("effect", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("effect IN ('allow', 'deny')", name="ck_security_profile_skills_effect"),
        sa.UniqueConstraint(
            "profile_id", "skill_id", name="uq_security_profile_skills_profile_skill"
        ),
    )
