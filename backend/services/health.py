"""Database liveness check for ``GET /api/health``.

Moved out of ``backend/api/health.py`` so the route imports no SQLAlchemy — health calls a service
function that performs the DB liveness probe. Semantics are identical to the pre-refactor inline
``_ping_db``: ``SELECT 1`` under a timeout, any failure (connect error,
query error, timeout) logs and returns ``False`` — the route then reports
``degraded`` with a 200, never a raise.

The session is opened lazily (no connection until ``execute``), so the
timeout covers the actual connect + query exactly as before, when the
``Depends(get_db)`` session was equally lazy.
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import text

from backend.constants import HEALTH_DB_PING_TIMEOUT_SECONDS
from backend.services._session import session

logger = logging.getLogger(__name__)


async def check_database(timeout_s: float = HEALTH_DB_PING_TIMEOUT_SECONDS) -> bool:
    """Return True when the database answers ``SELECT 1`` within *timeout_s*."""
    try:
        async with session() as db:
            await asyncio.wait_for(db.execute(text("SELECT 1")), timeout=timeout_s)
        return True
    except Exception:
        logger.exception("Health DB ping failed")
        return False


async def check_chat_runner(timeout_s: float = HEALTH_DB_PING_TIMEOUT_SECONDS) -> bool:
    """True when a chat runner is alive and the oldest queued
    chat turn has not waited past ``CHAT_QUEUE_STALL_SECONDS``. Any failure to
    read it counts as not ok."""
    from backend.services.chat_runners import runner_overview

    try:
        return (await asyncio.wait_for(runner_overview(), timeout=timeout_s)).healthy
    except Exception:
        logger.exception("Health chat runner check failed")
        return False


async def check_sandbox_runners(timeout_s: float = HEALTH_DB_PING_TIMEOUT_SECONDS) -> bool:
    """False when an enabled sandbox runner that records use (environments or
    services on it, or a live sandbox) failed its last health check. Informational, like the chat
    runner. Any failure to read it counts as not ok."""
    from backend.services.sandbox_runners import health_summary

    try:
        ok, _name = await asyncio.wait_for(health_summary(), timeout=timeout_s)
        return ok
    except Exception:
        logger.exception("Health sandbox runners check failed")
        return False
