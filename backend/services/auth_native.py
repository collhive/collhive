"""Service layer for the native (Electron/mobile) OIDC broker.

Backs ``backend/api/auth_native.py``. As with ``backend/services/auth_web.py``,
external HTTP (``backend.auth.oidc.discover``) and return-URL validation stay
in the router — only database access moves here. The native login route
reuses ``backend.services.auth_web``'s ``get_oidc_settings``/
``create_pending_oidc_state``/``get_public_url_value`` directly (identical
PKCE-state mechanics to the web flow, just with ``return_url``/``platform``
set — see that module's docstring).

``reap_expired_native_auth_codes`` is unrelated to the OIDC
broker above — it's the database half of ``backend/main.py``'s background
``_native_auth_codes_reaper`` loop, added here because ``native_auth_codes``
is this module's table.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import text

from backend.auth.session import build_bearer_token
from backend.constants import BEARER_SESSION_ABSOLUTE_DAYS, BEARER_SESSION_SLIDING_DAYS
from backend.db.constants import SessionTransport
from backend.services import _auth_shared
from backend.services._session import session

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExchangedSession:
    token: str
    expires_at: datetime


async def exchange_native_code(code: UUID) -> ExchangedSession | None:
    """Atomically consume a one-time native auth code and mint a bearer session.

    The delete-returning in ``_auth_shared.consume_native_auth_code`` is ONE
    statement — the single-use property (sharp edge #4) depends on
    there being no read-then-write window between "does this code exist" and
    "delete it". Returns None (with a WARNING logged per distinct reason) for:
    code not found/already used, code expired, or the owning user missing/
    inactive — the router maps every case to the SAME 401 ("Invalid or
    expired auth code").

    This collapsing is a DELIBERATE behavior change from the pre-refactor
    handler, not a preserved one: master returned two distinct 401 details —
    "Invalid or expired auth code" for a bad/expired code, but "User not
    found or inactive" for the missing/inactive-user case. That second
    message is an account-state oracle: it tells an attacker holding a
    stolen-but-otherwise-valid code whether the target account still exists
    and is active, which a bad/expired code never reveals. Collapsing both
    to one message removes that oracle. If a caller ever needs to
    distinguish the reasons again (e.g. for a support/ops view), do it from
    the WARNING logs below, not by re-splitting this return value.
    """
    async with session() as db:
        row = await _auth_shared.consume_native_auth_code(db, code)
        if row is None:
            await db.commit()
            logger.warning("Native exchange: code %s not found or already used", code)
            return None

        user_id, platform, code_expires_at = row.user_id, row.platform, row.expires_at

        now = datetime.now(UTC)
        if code_expires_at.tzinfo is None:
            code_expires_at = code_expires_at.replace(tzinfo=UTC)
        if now >= code_expires_at:
            # Already deleted above; just commit the deletion and reject.
            await db.commit()
            logger.warning("Native exchange: code %s was expired by %s", code, now)
            return None

        user = await _auth_shared.get_user(db, user_id)
        if user is None or not user.active:
            await db.commit()
            logger.warning("Native exchange: code %s user not found or inactive", code)
            return None

        sliding_ttl = timedelta(days=BEARER_SESSION_SLIDING_DAYS)
        absolute_ttl = timedelta(days=BEARER_SESSION_ABSOLUTE_DAYS)

        session_id = uuid4()
        await _auth_shared.create_web_session(
            db,
            id=session_id,
            user_id=user.id,
            # unused for bearer; populated to satisfy NOT NULL
            csrf_token=uuid4(),
            transport=SessionTransport.BEARER,
            platform=platform,
            created_at=now,
            last_active_at=now,
            absolute_expires_at=now + absolute_ttl,
        )
        expires_at = now + sliding_ttl
        await db.commit()

        token = build_bearer_token(session_id)
        logger.info(
            "Native bearer session created: user=%s platform=%s session=%s",
            user.email,
            platform,
            session_id,
        )
        return ExchangedSession(token=token, expires_at=expires_at)


async def revoke_session(session_id: UUID) -> bool:
    """Delete a bearer ``WebSession`` row by id. Returns True iff one existed."""
    async with session() as db:
        return await _auth_shared.delete_web_session_by_id(db, session_id)


async def reap_expired_native_auth_codes() -> int:
    """Delete every expired ``native_auth_codes`` row. Returns the count removed.

    the database half of ``backend/main.py``'s
    ``_native_auth_codes_reaper`` background loop — the ``while True`` /
    ``asyncio.sleep`` / catch-and-log loop body stays in ``main.py``
    (startup-lifecycle concern, not domain logic); only the ``DELETE`` moves
    here.
    """
    async with session() as db:
        result = await db.execute(text("DELETE FROM native_auth_codes WHERE expires_at < NOW()"))
        await db.commit()
        return result.rowcount
