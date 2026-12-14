"""mcp_servers: credential_scope + credential_scheme + credential_header.

Revision ID: 0102
Revises: 0101
Create Date: 2026-09-21

Additive migration, no backfill needed. `backend.agents.groups.base::_resolve_auth`
has always returned ``None`` for ``auth_type=static_api_key`` ("column not yet in
schema — no injection for v1") — the stored key was decrypted nowhere and no
outbound call ever carried it. This adds the three columns the injection needs:

  - ``credential_scope TEXT NOT NULL DEFAULT 'shared'`` (CHECK IN
    ``'shared'``/``'per_user'`` — ``McpCredentialScope``,
    ``backend/db/constants.py``). ``shared`` is the pre-existing
    behaviour, unchanged for every existing row: the one tenant-wide key
    already on ``mcp_servers.static_api_key``. ``per_user`` is new: each
    employee's own credential lives in the existing per-(user, server)
    ``oauth_tokens`` row (``access_token`` = the credential, no refresh,
    no expiry) — no new credential table.
  - ``credential_scheme TEXT NOT NULL DEFAULT 'bearer'`` (CHECK IN
    ``'bearer'``/``'basic'``/``'header'`` — ``McpCredentialScheme``). How
    the credential becomes an HTTP header:
    ``bearer`` -> ``Authorization: Bearer <credential>`` (the default,
    matches every static-key server that already existed before this
    migration and was silently unauthenticated); ``basic`` -> stored
    value is ``user:password``, CollHive base64-encodes it into
    ``Authorization: Basic ...`` — the admin never pastes base64 by hand;
    ``header`` -> the stored value goes verbatim into whatever header
    ``credential_header`` names.
  - ``credential_header TEXT NOT NULL DEFAULT 'Authorization'`` — the
    header name a ``header``-scheme server sends the credential under;
    unused (but still populated, for a uniform row shape) by ``bearer``/
    ``basic``, which always write to the standard ``Authorization``
    header.

Every existing row defaults to ``('shared', 'bearer', 'Authorization')`` —
behaviourally identical to what an already-injected ``Authorization: Bearer
<key>`` header would have been, which is exactly what the
injection side now does. No existing row's *behaviour* changes by
this migration alone; only the columns it needs come into existence here.

Reversible: downgrade drops the two CHECKs and the three columns. Safe
unconditionally — nothing downstream can have written a value these
defaults don't already cover.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0102"
down_revision = "0101"
branch_labels = None
depends_on = None

_TABLE = "mcp_servers"
_SCOPE_CHECK = "ck_mcp_servers_credential_scope"
_SCHEME_CHECK = "ck_mcp_servers_credential_scheme"
_SCOPE_VALUES = ("shared", "per_user")
_SCHEME_VALUES = ("bearer", "basic", "header")


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("credential_scope", sa.Text(), nullable=False, server_default="shared"),
    )
    op.add_column(
        _TABLE,
        sa.Column("credential_scheme", sa.Text(), nullable=False, server_default="bearer"),
    )
    op.add_column(
        _TABLE,
        sa.Column("credential_header", sa.Text(), nullable=False, server_default="Authorization"),
    )

    scope_quoted = ", ".join(f"'{v}'" for v in _SCOPE_VALUES)
    scheme_quoted = ", ".join(f"'{v}'" for v in _SCHEME_VALUES)
    op.create_check_constraint(_SCOPE_CHECK, _TABLE, f"credential_scope IN ({scope_quoted})")
    op.create_check_constraint(_SCHEME_CHECK, _TABLE, f"credential_scheme IN ({scheme_quoted})")


def downgrade() -> None:
    op.drop_constraint(_SCHEME_CHECK, _TABLE, type_="check")
    op.drop_constraint(_SCOPE_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, "credential_header")
    op.drop_column(_TABLE, "credential_scheme")
    op.drop_column(_TABLE, "credential_scope")
