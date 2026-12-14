"""What every ``Bus`` backend shares: the subscriber table and the single
dispatcher task that hands payloads to callbacks in arrival order, one at a
time (a callback is awaited before the next payload is handed out, so a
backend preserves the order it received and a subscriber never overlaps
itself)."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from backend.bus.protocol import Callback, GapListener

logger = logging.getLogger(__name__)


class DispatchingBus:
    def __init__(self) -> None:
        self._subs: dict[str, list[Callback]] = {}
        self._gap_listeners: list[GapListener] = []
        self._queue: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue()
        self._dispatcher: asyncio.Task[None] | None = None

    # --- subscribers ---------------------------------------------------------

    def _add_subscriber(self, channel: str, callback: Callback) -> bool:
        """Register; True when *channel* just got its first subscriber."""
        subs = self._subs.setdefault(channel, [])
        first = not subs
        if callback not in subs:
            subs.append(callback)
        return first

    def _remove_subscriber(self, channel: str, callback: Callback) -> bool:
        """Unregister; True when *channel* just lost its last subscriber."""
        subs = self._subs.get(channel)
        if subs is None:
            return False
        with contextlib.suppress(ValueError):
            subs.remove(callback)
        if not subs:
            del self._subs[channel]
            return True
        return False

    def add_gap_listener(self, listener: GapListener) -> None:
        if listener not in self._gap_listeners:
            self._gap_listeners.append(listener)

    def remove_gap_listener(self, listener: GapListener) -> None:
        with contextlib.suppress(ValueError):
            self._gap_listeners.remove(listener)

    def _fire_gap(self) -> None:
        for listener in list(self._gap_listeners):
            try:
                listener()
            except Exception:
                logger.exception("A bus gap listener failed")

    # --- dispatch ------------------------------------------------------------

    def _enqueue(self, channel: str, payload: bytes) -> None:
        self._queue.put_nowait((channel, payload))
        self._start_dispatcher()

    def _start_dispatcher(self) -> None:
        """Run the dispatcher while payloads wait; it ends when the queue is
        empty (no task idles forever), and the next payload starts it again."""
        if self._dispatcher is None or self._dispatcher.done():
            self._dispatcher = asyncio.create_task(self._dispatch_loop())

    async def _stop_dispatcher(self) -> None:
        task, self._dispatcher = self._dispatcher, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _dispatch_loop(self) -> None:
        while not self._queue.empty():
            channel, payload = self._queue.get_nowait()
            for callback in list(self._subs.get(channel, ())):
                if callback not in self._subs.get(channel, ()):
                    continue  # unsubscribed while this payload waited
                try:
                    await callback(payload)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("A bus subscriber failed on channel %s", channel)
