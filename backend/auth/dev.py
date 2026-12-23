from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from backend.constants import DEFAULT_DEV_AUTH_EMAIL, ENV_DEV_AUTH_EMAIL, env_str
from backend.db.constants import UserRole
from backend.services import _auth_shared
from backend.services._automations_engine import activate_user_skipping_missed_slots
from backend.services._dev_seed import (
    DEV_SSO_SUBJECT,
    connect_dev_seed_user_to_all_personas,
    is_dev_seed_user,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.identity import User

logger = logging.getLogger(__name__)

# Re-exported for convenience/discoverability at the auth boundary where the
# seed itself lives — ``backend.services._dev_seed`` is the one true
# definition (see that module's docstring for why it can't live here: a
# lower layer, ``_auth_shared``, needs it too, and importing this module
# back from there would be a cycle).
__all__ = [
    "get_or_create_dev_admin",
    "is_dev_seed_user",
]


async def get_or_create_dev_admin(db: AsyncSession) -> User:
    """Return the seeded dev-admin user (``role = 'admin'``), creating it on
    first call.

    **Reactivation.** If the row already exists but was
    deactivated — ``backend.db.seed.seed_dev_admin_deactivation`` does this
    at boot whenever ``DEV_AUTH_BYPASS`` is off — reactivate it here, the
    moment someone actually signs in through the bypass again. This
    function is only ever reached from a call site that has already
    confirmed the bypass IS on (see the call sites' own ``bypass_enabled``
    checks in ``backend/auth/jwt.py``, ``backend/api/auth_web.py``,
    ``backend/services/auth_web.py``, ``backend/api/chat.py``), so "the
    bypass is on" here always means "keep dev tooling working" — a
    previously-off-then-on-again toggle on the SAME database must not leave
    the dev admin permanently stuck inactive.

    There is no seed role any more: the seed is
    one ``users`` row identified by ``sso_subject = 'dev:bypass'``.

    **Debug grant.** The seed admin is created with
    ``debug_enabled = true``, and an existing seed row found here without it
    gets it back (idempotent — no write when already set), so local dev
    keeps DEBUG out of the box. The bypass itself grants no debug: the
    per-user flag is the only gate (``backend.services.debug_gate``). An
    admin who turns the seed's flag off sees it restored on the seed's next
    bypass sign-in.
    """
    logger.debug("Dev bypass token check")
    user = await _auth_shared.get_user_by_sso_subject(db, DEV_SSO_SUBJECT)
    if user is not None:
        changed = False
        if await activate_user_skipping_missed_slots(db, user):
            changed = True
            logger.info("Dev admin user reactivated (DEV_AUTH_BYPASS is on): %s", user.email)
        if not user.debug_enabled:
            user.debug_enabled = True
            changed = True
            logger.info("Dev admin user granted debug (DEV_AUTH_BYPASS is on): %s", user.email)
        if changed:
            await db.commit()
            await db.refresh(user)
        return user

    email = env_str(ENV_DEV_AUTH_EMAIL, DEFAULT_DEV_AUTH_EMAIL)
    user = await _auth_shared.create_user(
        db,
        email=email,
        display_name="Dev Admin",
        sso_subject=DEV_SSO_SUBJECT,
        role=UserRole.ADMIN,
        active=True,
    )
    # The dev admin is the one account seeded with the debug
    # grant (see the docstring) — every other user starts without it.
    user.debug_enabled = True
    # Access is persona connections only — a
    # freshly seeded dev admin is connected to every existing persona so
    # the employee chat works out of the box (see the helper's docstring).
    await db.flush()
    await connect_dev_seed_user_to_all_personas(db, user.id)
    await db.commit()
    await db.refresh(user)
    logger.info("Dev admin user seeded: %s", email)
    return user
