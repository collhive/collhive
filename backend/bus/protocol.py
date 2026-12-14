"""The ``Bus`` interface.

A bus moves opaque bytes between the processes of one deployment on named
channels. Everything above it - encryption, sequence numbers, the pointer to a
large frame, coalescing - lives in ``backend.turns.frame_bus``; a backend knows
none of it. A backend is a closed choice (``BUS_BACKEND``, ``resolve_bus_backend``)
and every backend must pass ``backend/tests/integration/test_bus_contract.py``.

Delivery contract (what the contract suite pins):

- a callback receives every payload published to its channel AFTER ``subscribe``
  returned, in the order they were published, one at a time per bus (a callback
  is awaited before the next payload is handed out);
- ``publish(..., session=db)`` is delivered when *db*'s transaction COMMITS and
  never if it rolls back; without a session it is delivered at once;
- after ``unsubscribe`` returns the callback is never called again;
- when the connection a backend listens on is lost and re-established, the
  gap listeners are called (payloads published meanwhile are lost).
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Any, Protocol

from backend.constants import DEFAULT_BUS_BACKEND, ENV_BUS_BACKEND

Callback = Callable[[bytes], Awaitable[None]]
GapListener = Callable[[], None]


class BusError(Exception):
    """The bus could not do what was asked (down, payload too large)."""


class BusPayloadTooLargeError(BusError):
    """The payload is over the backend's limit (``Bus.max_payload_bytes``)."""


class BusConfigError(RuntimeError):
    """``BUS_BACKEND`` names no backend (refuses to boot, like BLOB_STORE)."""


class BusBackend(StrEnum):
    POSTGRES = "postgres"


class Bus(Protocol):
    """The live bus of one process."""

    @property
    def max_payload_bytes(self) -> int:
        """The largest payload ``publish`` accepts."""
        ...

    @property
    def connected(self) -> bool:
        """True while the bus can deliver (the LISTEN connection is up)."""
        ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def publish(self, channel: str, payload: bytes, *, session: Any | None = None) -> None:
        """Send *payload* on *channel*. With *session* (the caller's
        ``AsyncSession``) it is delivered only if that session's transaction
        commits; without one it is delivered at once, holding a pooled
        connection for its one statement only. Raises ``BusError``."""

    async def subscribe(self, channel: str, callback: Callback) -> None:
        """Call *callback* for every payload on *channel* from now on; returns
        once the subscription is in effect."""

    async def unsubscribe(self, channel: str, callback: Callback) -> None: ...

    def add_gap_listener(self, listener: GapListener) -> None:
        """Call *listener* (synchronously, from the bus's task) whenever the
        connection was lost and re-established: anything may have been missed."""

    def remove_gap_listener(self, listener: GapListener) -> None: ...

    async def simulate_connection_loss(self) -> None:
        """Test hook: behave as if the listen connection had dropped (the
        contract suite uses it to check reconnect and the gap signal)."""


def resolve_bus_backend(raw: str | None = None) -> BusBackend:
    """Parse ``BUS_BACKEND`` into a ``BusBackend``. Pure (no I/O). Raises
    ``BusConfigError`` for anything outside the closed set - an explicit empty
    value included, which is rejected rather than defaulted (a validated
    closed-set enum, like ``BLOB_STORE``)."""
    # Deliberately NOT routed through env_str: BUS_BACKEND is a
    # validated closed-set enum, an explicit '' is rejected with a message naming
    # every valid value. Allowlisted in backend/tests/unit/test_no_bare_env_reads.py.
    if raw is None:
        raw = os.environ.get(ENV_BUS_BACKEND, DEFAULT_BUS_BACKEND)
    try:
        return BusBackend(raw.strip().lower())
    except ValueError:
        raise BusConfigError(
            f"{ENV_BUS_BACKEND}={raw!r} is not valid - must be one of "
            f"{sorted(b.value for b in BusBackend)} (unset defaults to "
            f"{DEFAULT_BUS_BACKEND!r})."
        ) from None
