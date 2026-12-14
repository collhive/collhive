"""Identity proxying — decrypt and return one user's OAuth access token.

the query moved to ``backend/services/_identity_proxy.py``
(private, db-taking); this module keeps the expiry check and the exceptions.
Never a shared service account — this always decrypts the specific
(user_id, mcp_server_id) pair the caller asks for.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from backend.services import _identity_proxy

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class TokenNotFoundError(Exception):
    """No OAuth token row exists for (user_id, mcp_server_id)."""


class TokenExpiredError(Exception):
    """Token exists but is expired and refresh is not yet implemented.

    Refresh requires oauth_token_url / client credentials on mcp_servers — pending schema addition.
    """


async def get_user_token(user_id: UUID, mcp_server_id: UUID, db: AsyncSession) -> str:
    """Decrypt and return the plaintext access token for (user_id, mcp_server_id).

    Raises TokenNotFoundError if no token row exists.
    Raises TokenExpiredError if the token is past expires_at (refresh not yet implemented).
    The returned string must not be logged or returned to any client.
    """
    row = await _identity_proxy.select_decrypted_token_row(db, user_id, mcp_server_id)

    if row is None:
        raise TokenNotFoundError(f"No token for user {user_id} / mcp_server {mcp_server_id}")

    if row.expires_at is not None:
        now = datetime.now(tz=UTC)
        expires_at = row.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if now >= expires_at:
            raise TokenExpiredError(
                f"Token for user {user_id} / mcp_server {mcp_server_id} has expired"
            )

    return row.plaintext
