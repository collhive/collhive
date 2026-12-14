"""Absolute-URL helpers shared by callers that already hold an open session.

Moved verbatim out of the former root-level ``backend/tenant_config.py`` — a
runtime helper module, distinct from the admin-domain
``backend/services/tenant_config.py`` (which owns the admin
read/write/audit surface for the whole ``tenant_config`` row). This module
has exactly two functions and both are unchanged, byte-for-byte, from what
used to live in ``backend/tenant_config.py``.

Every function here takes the CALLER's ``db`` and never opens one of its
own. All four real callers already hold an open ``AsyncSession`` when they
need a URL: ``backend/oauth/consent.py`` (both call sites already have
``db`` in scope), ``backend/services/auth_web.py`` (whose own
``get_public_url_value``/``get_frontend_url_value`` wrap these in a
session-owning ``session()`` block for callers that don't have one),
``backend/services/automation_webhooks.py``, and
``backend/services/_automations_shared.py``. Opening a second session in
here would check out a second connection inside a caller that already has
one — and ``get_frontend_url`` calls ``get_public_url`` internally, so it
would check out TWO. Same call as for
``backend/services/_tool_resolver.py`` — see that module's docstring for
the general shape this mirrors.

Do NOT add a function here that opens its own session.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models.tenant import TenantConfig


async def get_public_url(db: AsyncSession) -> str:
    result = await db.execute(select(TenantConfig.public_url).limit(1))
    value = result.scalar_one_or_none()
    if not value:
        raise RuntimeError(
            "tenant_config.public_url is NULL — seed never ran or value was cleared. "
            "Set tenant_config.public_url via the Branding page (or PUBLIC_URL env var + restart)."
        )
    return value


async def get_frontend_url(db: AsyncSession) -> str:
    """Return the redirect origin for post-login and post-logout redirects.

    Uses tenant_config.frontend_url (stripped) when non-empty; otherwise falls
    back to get_public_url(db). Never returns an empty string — falls through
    to the public_url RuntimeError when both are unset.
    """
    result = await db.execute(select(TenantConfig.frontend_url).limit(1))
    value = result.scalar_one_or_none()
    if value and value.strip():
        return value.strip().rstrip("/")
    return await get_public_url(db)
