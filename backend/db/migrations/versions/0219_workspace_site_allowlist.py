"""A site allowlist for workspaces, and the hosts it refused.

Revision ID: 0219
Revises: 0217
Create Date: 2026-12-29

* ``execution_environments.network_allowlist`` (TEXT[], NULL): the sites a workspace with internet
  access may reach. NULL is the whole public web, which every existing workspace keeps; a list is
  only those hosts (``host`` or ``*.host``, canonical form). CHECK
  ``ck_execution_environments_network_allowlist``: NULL, or a list of 1 to 64 entries with no NULL
  element, on a workspace whose ``internet_access`` is true. The grammar (names only, no port, no
  IP) needs the egress parser and is the service layer's: this CHECK is the shape.
* ``environment_egress_refusals``: the host names a workspace's allowlist refused, per workspace
  and host: a count, first and last time seen, and ``proxy_totals`` (the last cumulative total
  each runner's proxy reported, so a poll adds only increases). CASCADE from the workspace.

The upgrade changes nothing for an existing install: every workspace keeps ``NULL``. Downgrade
refuses while a workspace carries a list (removing the column would silently widen it to the
whole public web); an admin can clear the lists first.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0219"
down_revision = "0217"
branch_labels = None
depends_on = None

_CHECK = (
    "network_allowlist IS NULL OR (internet_access AND "
    "cardinality(network_allowlist) BETWEEN 1 AND 64 "
    "AND array_position(network_allowlist, NULL) IS NULL)"
)


def upgrade() -> None:
    op.add_column(
        "execution_environments",
        sa.Column("network_allowlist", postgresql.ARRAY(sa.Text()), nullable=True),
    )
    op.create_check_constraint(
        "ck_execution_environments_network_allowlist", "execution_environments", _CHECK
    )
    op.create_table(
        "environment_egress_refusals",
        sa.Column("mcp_server_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("host", sa.Text(), nullable=False),
        sa.Column("count", sa.BigInteger(), nullable=False),
        sa.Column("first_seen", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("last_seen", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column(
            "proxy_totals",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["mcp_server_id"], ["mcp_servers.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("mcp_server_id", "host"),
        sa.CheckConstraint("count >= 1", name="ck_environment_egress_refusals_count"),
        sa.CheckConstraint(
            "char_length(host) BETWEEN 1 AND 253", name="ck_environment_egress_refusals_host"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(proxy_totals) = 'object'", name="ck_environment_egress_refusals_totals"
        ),
    )
    op.create_index(
        "ix_environment_egress_refusals_recent",
        "environment_egress_refusals",
        ["mcp_server_id", "last_seen"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(
        sa.text("SELECT 1 FROM execution_environments WHERE network_allowlist IS NOT NULL LIMIT 1")
    ).first():
        raise RuntimeError(
            "Cannot downgrade 0219 while a workspace has a site allowlist: removing the column "
            "would let it reach the whole public web. Clear the lists first."
        )
    op.drop_index("ix_environment_egress_refusals_recent", table_name="environment_egress_refusals")
    op.drop_table("environment_egress_refusals")
    op.drop_constraint(
        "ck_execution_environments_network_allowlist", "execution_environments", type_="check"
    )
    op.drop_column("execution_environments", "network_allowlist")
