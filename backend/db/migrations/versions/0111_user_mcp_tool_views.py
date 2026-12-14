"""user_mcp_tool_views: each employee's own view of a per-user MCP server.

Revision ID: 0111
Revises: 0110
Create Date: 2026-09-30

Decision (maintainer, 2026-09-30): a
native MCP server whose dispatch credential is each employee's own static
credential (``auth_type=static_api_key``, ``credential_scope=per_user``)
keeps ONE shared catalogue (``mcp_servers.capability_manifest``, the
admin's), and each employee is offered only the declared tools their own
credential can also see. This table caches that per-employee view: the
tool names a ``tools/list`` made with the employee's credential returned,
and when it was fetched. Names only — descriptions and input schemas keep
coming from the catalogue. It narrows, never widens.

  - ``(user_id, mcp_server_id)`` is the primary key AND a composite FK to
    ``oauth_tokens (user_id, mcp_server_id)`` ``ON DELETE CASCADE``: a view
    exists only while the credential it was fetched with exists, so every
    path that deletes that credential row (disconnect, the admin's
    revoke-all, the server's switch away from OAuth or an OAuth scope
    change, server delete) deletes the view with it. A server edit that
    KEEPS the credential rows but changes what a view describes (the server
    stops being per-user static, its base URL changes, or its credential
    scheme or header changes) deletes the server's views explicitly
    (``backend.services.mcp_servers.update_mcp_server``). A credential
    REPLACE updates its row in place, so the FK never fires: the replace
    deletes the old view itself, and a fetch still in flight with the old
    credential stores nothing when it returns — ``fetch_view`` writes only
    while the credential row still holds the ciphertext the fetch was made
    with (``backend.services.user_tool_views``). There is
    no FK of its own to ``users`` or ``mcp_servers``: both are reached through
    ``oauth_tokens``, whose ``mcp_server_id`` cascades on server delete and
    whose ``user_id`` blocks a user delete (``admin_users`` refuses to
    delete a user holding a credential).
  - ``tool_names TEXT[] NOT NULL``, ``checked_at TIMESTAMPTZ NOT NULL``.

The table starts empty: no view means no filtering, exactly today's
behaviour, until an employee stores a credential or a dispatch fetches one.

Downgrade drops the table (a cache; nothing else reads it).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, UUID

revision = "0111"
down_revision = "0110"
branch_labels = None
depends_on = None

_TABLE = "user_mcp_tool_views"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("mcp_server_id", UUID(as_uuid=True), nullable=False),
        sa.Column("tool_names", ARRAY(sa.Text), nullable=False),
        sa.Column("checked_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("user_id", "mcp_server_id"),
        sa.ForeignKeyConstraint(
            ["user_id", "mcp_server_id"],
            ["oauth_tokens.user_id", "oauth_tokens.mcp_server_id"],
            ondelete="CASCADE",
            name="fk_user_mcp_tool_views_oauth_token",
        ),
    )


def downgrade() -> None:
    op.drop_table(_TABLE)
