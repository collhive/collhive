"""Service layer for admin identity reads.

Moved behaviour-preserving out of ``backend/api/admin/users.py``. Read-only —
user rows are written by the auth boundary (SSO bootstrap, dev seed) and
``/api/me``'s ``last_seen_at`` touch, never here.
"""

from __future__ import annotations

from sqlalchemy import or_, select

from backend.db.models.identity import User
from backend.db.models.tenant import TenantConfig
from backend.schemas.users import StaleClientResponse
from backend.services._session import session


async def list_stale_clients() -> list[StaleClientResponse]:
    """Users not seen since ``min_app_version`` was last raised.

    Returns ``[]`` when no ``tenant_config`` row exists or the minimum app
    version has never been raised (``min_version_updated_at IS NULL``) — there
    is no cutoff to compare against.
    """
    async with session() as db:
        cfg_result = await db.execute(select(TenantConfig).limit(1))
        config = cfg_result.scalar_one_or_none()
        if config is None or config.min_version_updated_at is None:
            return []

        cutoff = config.min_version_updated_at
        result = await db.execute(
            select(User).where(or_(User.last_seen_at.is_(None), User.last_seen_at < cutoff))
        )
        return [StaleClientResponse.model_validate(u) for u in result.scalars().all()]
