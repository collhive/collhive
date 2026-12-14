"""Per-user relay-connection registry for the Local MCP Relay.

Maintains a process-level in-memory map of ``user_id → relay-capable connections``
so that a local tool call issued by *any* of the user's sessions (web, mobile,
Electron) can be dispatched to the user's Electron desktop regardless of which
session's WebSocket is running the turn.

Lifecycle
---------
- On WebSocket open: the Electron client sends a ``relay_announce`` frame.
  The ``FrameRouter`` calls the ``on_relay_announce`` hook set by
  ``websocket_endpoint`` in ``chat.py``, which calls
  :meth:`RelayRegistry.register`.
- On WebSocket close: the ``websocket_endpoint`` finally-block calls
  :meth:`RelayRegistry.deregister` (idempotent — safe even if the announce
  never arrived).

Most-recently-registered connection wins (no fan-out).  The registry holds only
the connections of THIS process; a turn running on another process reaches the
user's desktop over the bus (``backend.api.relay_bus``, the shared
bus this module used to defer to).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from fastapi import WebSocket

from backend.api.ws_router import PendingReplyRegistry

logger = logging.getLogger(__name__)


@dataclass
class RelayConnection:
    """A relay-capable WebSocket connection.

    Bundles the raw WebSocket (for sending ``local_dispatch_request`` frames)
    with the ``PendingReplyRegistry`` for that same connection (to
    register/await the matching ``local_dispatch_result`` reply, which arrives
    over *that* connection's read loop).
    """

    websocket: WebSocket
    pending_replies: PendingReplyRegistry


class RelayRegistry:
    """In-memory per-process map of user_id → relay-capable connections.

    Most-recently-registered connection wins (no fan-out).  This process's
    connections only; other processes are reached over the bus (``relay_bus``).
    """

    def __init__(self) -> None:
        self._by_user: dict[str, list[RelayConnection]] = {}

    def register(self, user_id: str, conn: RelayConnection) -> None:
        """Register *conn* as a relay-capable connection for *user_id*.

        Appends the connection (most-recent last).  Duplicate entries for the
        same ``conn`` object are silently ignored to keep the list clean on
        spurious re-announcements.
        """
        bucket = self._by_user.setdefault(user_id, [])
        if conn not in bucket:
            bucket.append(conn)
            logger.debug(
                "RelayRegistry: registered relay connection for user %s (total=%d)",
                user_id,
                len(bucket),
            )

    def deregister(self, user_id: str, conn: RelayConnection) -> None:
        """Remove *conn* from the relay list for *user_id* (idempotent).

        Safe to call even if *conn* was never registered (e.g. the announce
        frame never arrived).  Drops the list entirely when it becomes empty.
        """
        bucket = self._by_user.get(user_id)
        if bucket is None:
            return
        try:
            bucket.remove(conn)
        except ValueError:
            return  # was never in the list — idempotent
        if not bucket:
            del self._by_user[user_id]
        logger.debug(
            "RelayRegistry: deregistered relay connection for user %s (remaining=%d)",
            user_id,
            len(bucket) if user_id in self._by_user else 0,
        )

    def get_active(self, user_id: str) -> RelayConnection | None:
        """Return the most-recently-registered relay connection for *user_id*.

        Returns ``None`` if no relay-capable connection is currently registered
        (e.g. the Electron app is not running or has not announced yet).
        """
        bucket = self._by_user.get(user_id)
        if not bucket:
            return None
        return bucket[-1]


# Module-level singleton — imported by chat.py and (in tests) directly.
relay_registry = RelayRegistry()
