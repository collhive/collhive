"""automations.persona_tools: a blueprint's steps run as the offering persona.

Revision ID: 0116
Revises: 0115
Create Date: 2026-10-04

an automation's AI step becomes "persona
P invokes skill S" — the persona's attached tools plus the skill's declared
ones, under the autonomy ceiling — behind a per-blueprint opt-in, so no
scheduled run gains the persona's tools without an admin's act.

  - ``automations.persona_tools BOOLEAN NOT NULL DEFAULT false``. Every
    existing row reads ``false`` — today's run, bit for bit (the pinned
    skill's declared tools only, the output written on the Supervisor
    model). ``true`` runs each AI step under the persona through which the
    owner reaches the blueprint (``persona_automations``), with that
    persona's tools and its own model writing the output.

Downgrade drops the column: the flag is configuration, not history, and a
blueprint downgraded to 0115 simply runs as every blueprint did then.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0116"
down_revision = "0115"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "automations",
        sa.Column(
            "persona_tools",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("automations", "persona_tools")
