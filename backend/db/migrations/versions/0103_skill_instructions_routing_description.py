"""Skills: instructions + routing_description.

Revision ID: 0103
Revises: 0102
Create Date: 2026-09-23

Additive only — the first slice of the target model
(``docs/architecture/domain-model.md``). Two new free-text columns:

  - ``instructions TEXT NOT NULL DEFAULT ''`` — the skill's task-only
    system prompt: what to do when it is invoked, with no persona framing.
    ``backend.agents.groups.base.GroupSubagent.run`` appends it (when
    non-empty) to the group subagent's system prompt; the group's own
    framing stays until persona prompts replace it with ``personas.prompt``.
  - ``routing_description TEXT NOT NULL DEFAULT ''`` — what the
    Supervisor's routing LLM will read. Nothing routes on it yet;
    the admin Skills list flags an empty one so admins can fill it in
    before routing reads it.

``NOT NULL DEFAULT ''`` rather than NULL: empty IS the "not set" state, and
one representation of it keeps the prompt-assembly check (``if
instructions``) and the admin "no routing description" pill free of a
NULL-vs-empty distinction nobody needs. Every existing row gets ``''``,
which leaves every existing skill's system prompt byte-identical.

Reversible: downgrade drops both columns (the text in them is lost — they
had no legacy home to restore it to).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0103"
down_revision = "0102"
branch_labels = None
depends_on = None

_TABLE = "skills"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("instructions", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        _TABLE,
        sa.Column("routing_description", sa.Text(), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column(_TABLE, "routing_description")
    op.drop_column(_TABLE, "instructions")
