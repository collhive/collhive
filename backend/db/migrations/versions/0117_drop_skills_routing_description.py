"""Skills: drop routing_description.

Revision ID: 0117
Revises: 0116
Create Date: 2026-10-05

nothing has read
``skills.routing_description`` — a turn goes to a
persona and a skill is invoked by the employee, never routed to; the ``/``
picker shows ``display_name`` + ``description``.

Backfill before the drop, so no text an admin wrote is lost: where a
skill's ``description`` is empty (NULL, or only whitespace — spaces, tabs,
newlines: the regex ``^\\s*$``, not ``btrim``, which strips spaces only) and its
``routing_description`` is not, the routing text becomes the description —
it was the only text the admin wrote for that skill. A skill that already
has a description keeps it unchanged; its routing text is dropped.

Downgrade restores the column as it was created in 0103 (``TEXT NOT NULL
DEFAULT ''``), empty on every row: the text that was folded into
``description`` stays there, and the text that was dropped is gone.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0117"
down_revision = "0116"
branch_labels = None
depends_on = None

_TABLE = "skills"
_COLUMN = "routing_description"


def upgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE skills SET description = routing_description "
            "WHERE coalesce(description, '') ~ '^\\s*$' "
            "AND routing_description !~ '^\\s*$'"
        )
    )
    op.drop_column(_TABLE, _COLUMN)


def downgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, sa.Text(), nullable=False, server_default=""),
    )
