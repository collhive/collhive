"""A service's network access.

Revision ID: 0184
Revises: 0183
Create Date: 2026-11-04

* ``services.network_access`` (``none`` | ``allowlist`` | ``public_web``, NOT NULL, CHECK):
  what the service's sandbox may reach. Backfilled from the allowlist so nothing about an
  existing service changes: ``allowlist`` where it has entries, ``none`` where it is empty.
  The pairing with the allowlist (``none`` and ``public_web`` need an empty one,
  ``allowlist`` a non-empty one) and the credential guard (``public_web`` carries no auth and
  no secret) are rules of the service layer, not CHECKs.

Downgrade refuses while any service is ``public_web`` (the old model could not express it, and
turning it into "no network" would silently change what the service does); otherwise it drops
the CHECK and the column. The value list is frozen here as a literal, never imported.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0184"
down_revision = "0183"
branch_labels = None
depends_on = None

_TABLE = "services"
_CK = "ck_services_network_access"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("network_access", sa.Text, nullable=False, server_default="none"),
    )
    op.execute(
        "UPDATE services SET network_access = 'allowlist' WHERE cardinality(network_allowlist) > 0"
    )
    op.create_check_constraint(_CK, _TABLE, "network_access IN ('none', 'allowlist', 'public_web')")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(
        sa.text("SELECT 1 FROM services WHERE network_access = 'public_web' LIMIT 1")
    ).first():
        raise RuntimeError(
            "Cannot downgrade 0184 while a public_web service exists: give it a network "
            "allowlist (or none) first."
        )
    op.drop_constraint(_CK, _TABLE, type_="check")
    op.drop_column(_TABLE, "network_access")
