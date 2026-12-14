"""A per-user static MCP server holds no shared key.

Revision ID: 0112
Revises: 0111
Create Date: 2026-10-01

Decision (maintainer, 2026-10-01): a key stored before a
switch to Per-user is never used, in any scenario. Each employee's own
credential is sent on their calls, and an admin-initiated call (Refresh
Manifest, Test Connection) uses the acting admin's own credential;
``backend.services.mcp_credentials.resolve_admin_auth_headers`` no longer
reads ``static_api_key`` for a per-user server, and
``backend.services.mcp_servers.update_mcp_server`` clears it whenever the
resulting row is per-user static.

A row that was already per-user before that change can still hold a key
from an earlier shared life. Left in place it is a secret nothing can use
— and one a later switch back to Shared would silently start sending
again. Upgrade clears it, once:

  - ``static_api_key`` -> NULL on every row with ``auth_type =
    'static_api_key'`` and ``credential_scope = 'per_user'``.
  - Every other row, shared static servers included, keeps its key.

Downgrade is a no-op: the cleared keys are not recoverable (they were
pgcrypto ciphertext; nothing kept a copy). The schema is unchanged either
way.
"""

from __future__ import annotations

from alembic import op

revision = "0112"
down_revision = "0111"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE mcp_servers SET static_api_key = NULL "
        "WHERE auth_type = 'static_api_key' AND credential_scope = 'per_user' "
        "AND static_api_key IS NOT NULL"
    )


def downgrade() -> None:
    # The keys cleared by upgrade are not recoverable — nothing to restore.
    pass
