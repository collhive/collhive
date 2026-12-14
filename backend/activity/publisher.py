"""Writes this process's activity snapshot every few seconds.

One background task per process (``all``, ``web`` and ``worker``). Each write
uses its own short session (no connection held between writes). A
failed write logs a WARNING and the loop goes on. The row is deleted on a clean
stop.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from backend.activity.process import IDENTITY, ProcessIdentity
from backend.activity.snapshot import build_snapshot
from backend.bus import bus_installed, get_bus
from backend.constants import PROCESS_ACTIVITY_INTERVAL_SECONDS
from backend.services.process_activity import delete_process_activity, upsert_process_activity

logger = logging.getLogger(__name__)


def bus_listen_connected() -> bool | None:
    """Whether this process's bus LISTEN connection is up; ``None`` where it runs
    no bus."""
    return get_bus().connected if bus_installed() else None


class ActivityPublisher:
    def __init__(
        self,
        *,
        identity: ProcessIdentity = IDENTITY,
        interval_seconds: float = PROCESS_ACTIVITY_INTERVAL_SECONDS,
        listen_connected: Callable[[], bool | None] = bus_listen_connected,
        chat_slots: Callable[[], tuple[int, int] | None] = lambda: None,
    ) -> None:
        self._identity = identity
        self._interval = interval_seconds
        self._listen_connected = listen_connected
        self._chat_slots = chat_slots
        self._task: asyncio.Task[None] | None = None

    async def publish_once(self) -> None:
        snapshot = build_snapshot(
            listen_connected=self._listen_connected, chat_slots=self._chat_slots
        )
        await upsert_process_activity(
            self._identity.process_id,
            role=self._identity.role,
            label=self._identity.label,
            application_name=self._identity.application_name,
            started_at=self._identity.started_at,
            snapshot=snapshot,
        )

    async def _loop(self) -> None:
        while True:
            try:
                await self.publish_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Writing the process activity snapshot failed", exc_info=True)
            await asyncio.sleep(self._interval)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="process-activity-publisher")

    async def stop(self) -> None:
        """Stop writing and remove this process's row."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        try:
            await delete_process_activity(self._identity.process_id)
        except Exception:
            logger.warning("Removing the process activity row failed", exc_info=True)
