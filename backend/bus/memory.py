"""An in-process ``Bus``: payloads published here are
delivered to this process's subscribers only.

It exists so that a process which never started the real bus (a test, a script)
still has ONE delivery path, and so the contract suite runs against two
backends. It is not a ``BUS_BACKEND`` value: a deployment always uses
``postgres``. A transaction-bound publish is delivered after the session's
transaction commits and dropped on rollback, like the Postgres backend's
``pg_notify`` inside the transaction.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import event

from backend.bus.base import DispatchingBus
from backend.bus.protocol import BusPayloadTooLargeError, Callback

# The same budget as the Postgres backend, so code above the bus exercises the
# large-frame path identically on both.
MEMORY_MAX_PAYLOAD_BYTES = 5900


class MemoryBus(DispatchingBus):
    def __init__(self, max_payload_bytes: int = MEMORY_MAX_PAYLOAD_BYTES) -> None:
        super().__init__()
        self._max_payload_bytes = max_payload_bytes
        self.connected_flag = True

    @property
    def max_payload_bytes(self) -> int:
        return self._max_payload_bytes

    @property
    def connected(self) -> bool:
        return self.connected_flag

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        await self._stop_dispatcher()

    async def publish(self, channel: str, payload: bytes, *, session: Any | None = None) -> None:
        if len(payload) > self._max_payload_bytes:
            raise BusPayloadTooLargeError(
                f"payload of {len(payload)} bytes is over the {self._max_payload_bytes} limit"
            )
        if session is None:
            self._enqueue(channel, payload)
            return
        sync_session = session.sync_session
        live = [True]

        def _commit(_session: Any) -> None:
            if live[0]:
                live[0] = False
                self._enqueue(channel, payload)

        def _rollback(_session: Any) -> None:
            # The transaction this publish belonged to is gone: never delivered.
            live[0] = False

        event.listen(sync_session, "after_commit", _commit, once=True)
        event.listen(sync_session, "after_rollback", _rollback, once=True)
        # An open transaction is what commits (a session with none has nothing
        # to commit, so nothing would ever be delivered).
        await session.connection()

    async def subscribe(self, channel: str, callback: Callback) -> None:
        self._add_subscriber(channel, callback)

    async def unsubscribe(self, channel: str, callback: Callback) -> None:
        self._remove_subscriber(channel, callback)

    async def simulate_connection_loss(self) -> None:
        """Test hook: behave as if the listen connection dropped and came back."""
        self._fire_gap()
