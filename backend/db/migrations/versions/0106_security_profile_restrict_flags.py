"""Security_profiles.restrict_servers / restrict_skills.

Revision ID: 0106
Revises: 0105
Create Date: 2026-09-24

Whether a profile's server list or skill list is a WHITELIST is now an
explicit flag on the profile, not inferred from "at least one allow row
exists". Allow rows CASCADE away with their target (deleting the server or
skill), and an inferred whitelist that lost its last row silently widened
the profile to "everything" — fail open. With the flag, a whitelist whose
list emptied by cascade denies everything of that kind (and is reported as
an ``allow_list_empty`` warning).

``BOOLEAN NOT NULL DEFAULT false``; backfilled ``true`` for every profile
that already has an allow entry of that kind, so no existing whitelist
changes meaning. Tool allow lists stay per server and inferred: their rows
only cascade when the server itself is deleted, which removes every tool
they could allow as well.

Reversible: downgrade drops both columns.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0106"
down_revision = "0105"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for column in ("restrict_servers", "restrict_skills"):
        op.add_column(
            "security_profiles",
            sa.Column(column, sa.Boolean(), nullable=False, server_default=sa.text("false")),
        )
    op.execute(
        "UPDATE security_profiles SET restrict_servers = true WHERE id IN "
        "(SELECT profile_id FROM security_profile_servers WHERE effect = 'allow')"
    )
    op.execute(
        "UPDATE security_profiles SET restrict_skills = true WHERE id IN "
        "(SELECT profile_id FROM security_profile_skills WHERE effect = 'allow')"
    )


def downgrade() -> None:
    op.drop_column("security_profiles", "restrict_skills")
    op.drop_column("security_profiles", "restrict_servers")
