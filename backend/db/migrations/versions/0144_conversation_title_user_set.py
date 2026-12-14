"""Mark a conversation title as user-set.

Revision ID: 0144
Revises: 0143
Create Date: 2026-10-21

Decision 2026-10-21: an employee can rename any conversation they own,
and a manual name always wins. ``conversations.title_user_set`` is the marker
the auto-title generator's conditional write checks, so a rename that lands
while the generator is still running is never overwritten. Existing rows
(generated or automation-seeded titles) are not user-set.

Downgrade: drops the column; renamed titles stay as ordinary titles.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0144"
down_revision = "0143"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("title_user_set", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.drop_column("conversations", "title_user_set")
