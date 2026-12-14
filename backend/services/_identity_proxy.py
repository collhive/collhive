"""Query helper for the identity-proxy token lookup.

Private to ``backend/identity/proxy.py``. Takes the CALLER's already-open
``db`` session and never opens its own — for consistency with the other
identity/RBAC modules migrated in this change (see
``backend/services/_rbac_enforce.py``'s docstring for the general rationale).
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

from backend.db.models.credentials import OauthToken
from backend.services.credential_crypto import decrypt_column

if TYPE_CHECKING:
    from sqlalchemy.engine import Row
    from sqlalchemy.ext.asyncio import AsyncSession


async def select_decrypted_token_row(
    db: AsyncSession, user_id: UUID, mcp_server_id: UUID
) -> Row | None:
    """Wraps the original ``get_user_token``'s query, verbatim."""
    result = await db.execute(
        select(
            decrypt_column(OauthToken.access_token).label("plaintext"),
            OauthToken.expires_at,
        ).where(
            OauthToken.user_id == user_id,
            OauthToken.mcp_server_id == mcp_server_id,
        )
    )
    return result.one_or_none()
