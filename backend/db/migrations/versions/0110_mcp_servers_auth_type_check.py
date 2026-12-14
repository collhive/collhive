"""mcp_servers.auth_type becomes a closed set.

Revision ID: 0110
Revises: 0109
Create Date: 2026-09-30

Decision (maintainer, 2026-09-30): the column
accepts only ``none``, ``static_api_key`` and ``oauth`` (``McpAuthType``,
``backend/db/constants.py``), or NULL, which means the same as ``none``.
The native "Add server" form used to write a different vocabulary
(``bearer``, ``api_key``, ``oauth2``) that the backend never understood, so
such a server was called with no credentials at all.

Upgrade maps existing values onto the closed set, then adds
``ck_mcp_servers_auth_type``:

  - ``bearer`` and ``api_key`` -> ``static_api_key`` (the static-key shape
    the admin meant). A row with no ``static_api_key`` stored still calls
    unauthenticated, as before, until a key is entered. A row that already
    holds one (the patch endpoint stored the key whatever the
    ``auth_type``) starts sending it from this migration on, under the
    row's existing ``credential_scope``/``credential_scheme``.
  - ``oauth2`` -> ``oauth`` only when the row carries a complete OAuth
    config: ``oauth_authorize_url``, ``oauth_token_url`` and
    ``oauth_client_id`` all non-blank (after trimming whitespace), and
    ``oauth_client_secret`` non-NULL. That is the set the patch endpoint
    requires before it accepts ``oauth``, and the consent callback fails
    without the secret. Every other ``oauth2`` row -> ``none``. An
    ``oauth`` server with no stored token blocks each call behind a
    consent prompt, which cannot complete without that config; a row the
    create form wrote never went through the Edit panel's OAuth fields,
    so mapping it to ``oauth`` would turn calls that went out
    unauthenticated into calls that cannot be made. ``none`` keeps what
    such a row does today.
  - any other non-NULL value -> ``none``, which is what such a row already
    did at runtime; without this, a free-text value would fail the CHECK
    and abort the upgrade.
  - NULL stays NULL; the column stays nullable.

Downgrade drops the CHECK and leaves the data as it is: the mapped values
are all valid under the old, unconstrained column, and the original
spellings are not recoverable.
"""

from __future__ import annotations

from alembic import op

revision = "0110"
down_revision = "0109"
branch_labels = None
depends_on = None

_TABLE = "mcp_servers"
_CHECK = "ck_mcp_servers_auth_type"
_VALUES = ("none", "static_api_key", "oauth")


def _non_blank(column: str) -> str:
    """SQL: *column* is non-NULL and not empty or whitespace-only."""
    return f"COALESCE(btrim({column}, E' \\t\\r\\n'), '') <> ''"


def upgrade() -> None:
    quoted = ", ".join(f"'{v}'" for v in _VALUES)
    op.execute(
        f"UPDATE {_TABLE} SET auth_type = 'static_api_key' WHERE auth_type IN ('bearer', 'api_key')"
    )
    op.execute(
        f"UPDATE {_TABLE} SET auth_type = 'oauth' WHERE auth_type = 'oauth2' "
        f"AND {_non_blank('oauth_authorize_url')} "
        f"AND {_non_blank('oauth_token_url')} "
        f"AND {_non_blank('oauth_client_id')} "
        "AND oauth_client_secret IS NOT NULL"
    )
    # Any oauth2 row left here has no complete OAuth config; the next step
    # maps it to 'none' along with every other value outside the set.
    op.execute(
        f"UPDATE {_TABLE} SET auth_type = 'none' "
        f"WHERE auth_type IS NOT NULL AND auth_type NOT IN ({quoted})"
    )
    op.create_check_constraint(_CHECK, _TABLE, f"auth_type IN ({quoted})")


def downgrade() -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
