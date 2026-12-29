"""Secret questions: a password or a one-time code the model never sees.

Revision ID: 0218
Revises: 0217
Create Date: 2026-12-29

Decisions 2026-12-29: the ``ask_user`` tool may ask the employee for a secret (a password, a
one-time code) that is delivered to a tool of the same turn and never shown to the model.

* ``messages.secret_answers`` BYTEA NULL: on the turn's PROMPT row, the values the employee typed
  for the turn, as JSON sealed with the owner's key (``backend/services/turn_secrets.py``). NULL
  for almost every message, and again as soon as the turn ends in any way (the writer that ends it
  clears it; the housekeeping pass is the backstop).
* ``security_profiles.allow_secret_questions`` BOOLEAN NOT NULL DEFAULT true: a profile may refuse
  secret questions for the employees it covers. Every existing profile keeps allowing them.

Downgrade drops both columns (the values and the switch go with them).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0218"
down_revision = "0217"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("secret_answers", sa.LargeBinary(), nullable=True))
    op.add_column(
        "security_profiles",
        sa.Column(
            "allow_secret_questions",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )


def downgrade() -> None:
    op.drop_column("security_profiles", "allow_secret_questions")
    op.drop_column("messages", "secret_answers")
