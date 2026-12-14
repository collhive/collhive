"""Daily background task: deletes conversations older than the configured retention window.

Mirrors ``backend/automations/scheduler.py``'s shape (the
conversations slice of the service-layer migration): the loop lives
here, in the domain's own module, and owns its session lifecycle by sourcing
from the ``backend.services._session`` seam rather than importing
``AsyncSessionLocal`` directly (the precedent — see that module's
docstring). The actual query is a private db-taking helper,
``backend.services._conversations_persistence.reap_expired_conversations``,
which this loop calls with its own per-tick session.

Previously the loop lived inline in ``backend/main.py`` as
``_conversation_retention_reaper``, opening ``AsyncSessionLocal()`` directly;
moving it here does not change its transaction boundary — it is still
exactly one session, one DELETE, one commit per tick, unchanged. Registered
in ``backend/main.py``'s lifespan via ``asyncio.create_task``, alongside the
other reaper tasks.
"""

import asyncio
import logging

from backend.services._conversations_persistence import reap_expired_conversations
from backend.services._session import session
from backend.services.attachment_uploads import reap_expired_pending_uploads

logger = logging.getLogger(__name__)

_CONVERSATION_REAPER_INTERVAL_S = 86_400  # 24 hours


async def run_conversation_reaper_loop() -> None:
    """Main loop — runs until cancelled. Never raises; errors are logged and retried next tick."""
    while True:
        await asyncio.sleep(_CONVERSATION_REAPER_INTERVAL_S)
        try:
            async with session() as db:
                await reap_expired_conversations(db)
        except Exception:
            logger.exception("Conversation retention reaper error")
        # Uploads never bound to a message (older than
        # PENDING_UPLOAD_TTL_SECONDS) go on the same tick, with their blobs.
        try:
            removed = await reap_expired_pending_uploads()
            if removed:
                logger.info("Pending upload reaper: removed %d unsent upload(s)", removed)
        except Exception:
            logger.exception("Pending upload reaper error")
