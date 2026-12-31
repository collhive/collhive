"""WebSocket frame routing layer.

Sits above the raw WebSocket transport and classifies inbound frames by ``type``
before dispatching them to the appropriate handler.  Outbound framing (sending
frames to the client) is unchanged and still handled directly by the callers.

Design
------
The router owns the single ``websocket.receive_json()`` read loop.  Every inbound
frame is inspected for a ``type`` field and routed to one of:

- **Chat turn handler** — frames whose ``type`` is in ``CHAT_TURN_FRAME_TYPES``
  (currently ``{"message", "prompt"}`` — employee chat and admin-agent turns,
  respectively; a frame with no explicit ``type`` is also treated as a chat
  turn frame for backwards compat).
- **Pending-reply resolution** — frames whose ``type`` is in
  ``REPLY_FRAME_TYPES`` and carry a ``request_id`` field.  The router resolves
  the matching ``asyncio.Future`` in the ``PendingReplyRegistry``; if no future
  is registered for that ``request_id`` the frame is logged and dropped.
- **Unknown / unhandled** — logged at DEBUG and dropped; the connection stays open.

Concurrency model
-----------------
Turns are **serialised** (one active at a time) but the read loop runs
**concurrently** with the active turn so it can receive ``local_dispatch_result``
reply frames while the turn is suspended waiting for them.

Each chat-turn frame is dispatched as an ``asyncio.Task`` (``_active_turn``).
The read loop never ``await``s the turn task directly; it returns immediately to
``receive_json()`` so that relay-reply frames can resolve their
``PendingReplyRegistry`` futures while the turn is in-flight.

If a *second* chat-turn frame arrives before the first turn completes, the
router logs a warning and drops it — the v1 client is strictly request/response
and must not send overlapping turns.

On disconnect / loop exit, the ``_active_turn`` task is cancelled before
``pending_replies.cancel_all()`` (already called in ``close()``).  The clean-
disconnect contract (``WebSocketDisconnect`` propagated to the caller) is
preserved.

Detached mode
--------------------------
The employee chat endpoint passes ``start_turn``: a coroutine function that
hands the turn frame to the turn runner (after ending a paused turn the new
prompt replaces) (``backend.turns``). The turn is then
NOT owned by this connection: the router creates no task, tracks none, and a
disconnect cancels nothing - the runner keeps the turn and its owner may watch
it from another socket. Frames the runner owns (``stop``, ``watch``,
``unwatch``, and pause replies) go to ``frame_handlers`` / ``reply_hook``
instead of the per-connection registry. The Admin Assistant's socket keeps the
default mode: its turns are short and its confirm gate needs the live socket.

Extension point
---------------
To add a new reply frame type::

    # 1.  Add the type string to REPLY_FRAME_TYPES.
    REPLY_FRAME_TYPES: frozenset[str] = frozenset({
        "local_dispatch_result",
        "my_new_reply_type",
    })

    # 2.  Register a pending reply before sending the request frame:
    fut = router.pending_replies.register(request_id)

    # 3.  Await the reply (with a timeout):
    result_frame = await router.pending_replies.await_reply(request_id, timeout=30.0)

The router resolves the future automatically when a frame with the matching
``request_id`` arrives.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Coroutine

from fastapi import WebSocket, WebSocketDisconnect

from backend.constants import WS_AUTH_FRAME_MAX_BYTES, WS_AUTH_FRAME_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Frame classification constants
# ---------------------------------------------------------------------------

# Frame types that carry the user's chat message and must be processed as a
# turn.  A frame is also treated as a chat turn if it has no ``type`` field
# (backwards-compat with legacy clients that omit the field).
#
# ``"prompt"`` is the admin-agent WS turn frame (
# backend/api/admin/agent_ws.py); ``"message"`` is the employee chat turn
# frame (backend/api/chat.py). Both are dispatched identically by the router.
CHAT_TURN_FRAME_TYPES: frozenset[str] = frozenset({"message", "prompt"})

# Frame types that are replies to an outstanding request sent to the client.
# Adding ``"local_dispatch_result"`` here makes the router resolve
# the matching PendingReplyRegistry future when the frame arrives.
# ``"confirm_reply"`` is the admin's Approve/Decline
# answer to a ``confirm_request`` frame sent by
# ``backend.api.admin.agent_ws``'s WS confirm_cb — see that module.
# ``"tool_limit_reply"`` is the employee's Continue / Stop here
# answer to a ``tool_limit_prompt`` frame — the soft tool-call limit's pause.
# the paused turn holds no task: the reply is taken
# by the endpoint's ``reply_hook`` (``backend.api.chat_pauses``), which answers
# the stored pause, never a pending future. ``"user_choice_reply"``
# is the same for an ``ask_user`` question: the answer or Skip of
# a ``user_choice_prompt`` frame.
REPLY_FRAME_TYPES: frozenset[str] = frozenset(
    {
        "local_dispatch_result",
        "confirm_reply",
        "tool_limit_reply",
        "user_choice_reply",
        "tool_confirm_reply",
    }
)

# Frame type sent by the Electron client on connect to announce that this
# connection can host local-tool dispatches.  The router
# calls the ``on_relay_announce`` hook (set by the WS endpoint) when it
# receives this frame so the endpoint can register the connection in the
# per-user relay registry.
RELAY_ANNOUNCE_FRAME_TYPE = "relay_announce"

# Frames the turn runner owns in detached mode: Stop a
# conversation's turn, and (un)subscribe this connection to a conversation's
# live frames. Handled by the async callables in ``FrameRouter.frame_handlers``.
STOP_FRAME_TYPE = "stop"
WATCH_FRAME_TYPE = "watch"
UNWATCH_FRAME_TYPE = "unwatch"
# The owner has seen a conversation's latest reply.
SEEN_FRAME_TYPE = "conversation_seen"
# The chat page reports which conversation it shows and whether the page is visible (a device
# with notifications on is not notified of a conversation it is looking at).
PRESENCE_FRAME_TYPE = "presence"
RUNNER_FRAME_TYPES: frozenset[str] = frozenset(
    {STOP_FRAME_TYPE, WATCH_FRAME_TYPE, UNWATCH_FRAME_TYPE, SEEN_FRAME_TYPE, PRESENCE_FRAME_TYPE}
)


# ---------------------------------------------------------------------------
# Pending-reply registry
# ---------------------------------------------------------------------------


class PendingReplyRegistry:
    """A map of ``request_id → asyncio.Future`` for request/reply matching.

    Callers (e.g. a relay dispatcher) register a pending reply before
    sending a request frame to the client.  The frame router resolves the future
    when the matching reply frame arrives.

    All operations are synchronous except :meth:`await_reply`, which is a
    coroutine so callers can ``await`` with a timeout.
    """

    def __init__(self) -> None:
        self._pending: dict[str, asyncio.Future[dict]] = {}

    # --- producer side (called by the dispatcher) ---

    def register(self, request_id: str) -> asyncio.Future[dict]:
        """Register a pending reply for *request_id*.

        Returns the ``Future`` that will be resolved when the reply arrives.
        Raises ``RuntimeError`` if *request_id* is already registered (the
        dispatcher must not re-use IDs without cancelling first).
        """
        if request_id in self._pending:
            raise RuntimeError(
                f"request_id {request_id!r} is already registered in PendingReplyRegistry"
            )
        loop = asyncio.get_event_loop()
        fut: asyncio.Future[dict] = loop.create_future()
        self._pending[request_id] = fut
        return fut

    async def await_reply(self, request_id: str, timeout: float = 30.0) -> dict:
        """Await the reply for *request_id*, with a *timeout* in seconds.

        Removes the registration on completion (success or timeout).

        Raises:
            KeyError: if *request_id* was never registered.
            asyncio.TimeoutError: if no reply arrives within *timeout* seconds.
        """
        fut = self._pending.get(request_id)
        if fut is None:
            raise KeyError(f"No pending reply registered for request_id {request_id!r}")
        try:
            return await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
        finally:
            self._pending.pop(request_id, None)

    # --- consumer side (called by the router) ---

    def resolve(self, request_id: str, frame: dict) -> bool:
        """Resolve the future for *request_id* with *frame*.

        Returns ``True`` if a pending future was found and resolved, ``False``
        if *request_id* is not registered (caller should log + drop the frame).
        """
        fut = self._pending.get(request_id)
        if fut is None:
            return False
        if not fut.done():
            fut.set_result(frame)
        # The registration is cleaned up by await_reply's finally block, so
        # we leave it in place here (the awaiter may not have run yet).
        return True

    def discard(self, request_id: str) -> None:
        """Drop the registration for *request_id* without awaiting it — for a
        request frame that could not be sent. A no-op when it
        is not registered."""
        fut = self._pending.pop(request_id, None)
        if fut is not None and not fut.done():
            fut.cancel()

    def cancel_all(self) -> None:
        """Cancel all pending futures.  Called on connection close."""
        for fut in self._pending.values():
            if not fut.done():
                fut.cancel()
        self._pending.clear()

    @property
    def pending_count(self) -> int:
        """Number of currently registered pending replies."""
        return len(self._pending)


# ---------------------------------------------------------------------------
# Turn handler type alias
# ---------------------------------------------------------------------------

# The chat module passes _process_turn as the turn handler.  The signature
# expected by the router: (websocket, frame_data) → None (coroutine).
TurnHandler = Callable[[dict], Coroutine[None, None, None]]


# ---------------------------------------------------------------------------
# Frame router
# ---------------------------------------------------------------------------


async def read_auth_frame(websocket: WebSocket) -> str:
    """Read the session token a client sends as its FIRST frame, ``{"type":"auth","token":"..."}``.

    The token travels in a frame, not in the URL, because a URL is written to access logs
    (uvicorn's own WebSocket line, a proxy's). Raises ``ValueError`` when the frame is missing,
    late (``WS_AUTH_FRAME_TIMEOUT_SECONDS``), binary, longer than ``WS_AUTH_FRAME_MAX_BYTES``
    (refused BEFORE it is parsed), not JSON or not an auth frame; the caller closes the socket
    exactly as it does for a bad token. The frame is never logged. This runs before the client
    is authenticated, so it is read as a raw message, never through ``receive_json``.
    """
    try:
        message = await asyncio.wait_for(websocket.receive(), WS_AUTH_FRAME_TIMEOUT_SECONDS)
    except Exception:
        raise ValueError("Missing auth credentials") from None
    text = message.get("text") if message.get("type") == "websocket.receive" else None
    # A character is at least one byte, so a long string is refused without encoding it.
    if (
        not isinstance(text, str)
        or len(text) > WS_AUTH_FRAME_MAX_BYTES
        or len(text.encode("utf-8")) > WS_AUTH_FRAME_MAX_BYTES
    ):
        raise ValueError("Missing auth credentials")
    try:
        frame = json.loads(text)
    except ValueError:
        raise ValueError("Missing auth credentials") from None
    token = frame.get("token") if isinstance(frame, dict) and frame.get("type") == "auth" else None
    if not isinstance(token, str) or not token:
        raise ValueError("Missing auth credentials")
    return token


class FrameRouter:
    """Per-connection frame router.

    Owns the ``websocket.receive_json()`` read loop for one WebSocket
    connection.  Classifies each inbound frame and dispatches to the
    appropriate handler.

    Args:
        websocket: The accepted WebSocket connection.
        turn_handler: Coroutine function ``(frame_data: dict) -> None``
            called for every chat-turn frame.  Runs as a background task so
            the read loop stays free to receive relay-reply frames.

    Concurrency model
    -----------------
    Each chat-turn frame is launched as ``asyncio.create_task(turn_handler(data))``,
    tracked as ``_active_turn``.  The read loop returns immediately to
    ``receive_json()`` without awaiting the task, so ``local_dispatch_result``
    frames can resolve ``PendingReplyRegistry`` futures while the turn is
    suspended.

    Turns are serialised: if a second chat-turn frame arrives while
    ``_active_turn`` is still running, the router logs a warning and drops it.
    The v1 client is strictly request/response and must not overlap turns.

    On disconnect, ``_active_turn`` is cancelled before ``close()`` is called.
    """

    def __init__(
        self,
        websocket: WebSocket,
        turn_handler: TurnHandler,
        *,
        start_turn: Callable[[dict], Awaitable[None] | None] | None = None,
    ) -> None:
        self._ws = websocket
        self._turn_handler = turn_handler
        self._start_turn = start_turn
        self.pending_replies = PendingReplyRegistry()
        self._active_turn: asyncio.Task | None = None
        # Detached mode: handlers for the runner-owned frame types
        # (``RUNNER_FRAME_TYPES``), and a first look at every reply frame (a
        # turn's pause answer): returns True when the runner took it.
        self.frame_handlers: dict[str, Callable[[dict], Coroutine[None, None, None]]] = {}
        self.reply_hook: Callable[[dict], Awaitable[bool]] | None = None
        # Optional hook called when the client sends a relay_announce frame.
        # Set by the WS endpoint after construction so it can register the
        # connection in the per-user relay registry without a circular import.
        self.on_relay_announce: Callable[[], None] | None = None

    async def run(self) -> None:
        """Start the frame-routing loop.

        Reads frames until the client disconnects.  Raises ``WebSocketDisconnect``
        on clean close so the caller can log/clean up (same contract as before).
        Raises nothing on unknown frame types — those are logged and ignored.
        """
        try:
            while True:
                try:
                    data = await self._ws.receive_json()
                except WebSocketDisconnect:
                    # Propagate to the caller — same contract as the old bare loop.
                    raise
                except Exception:
                    # Non-JSON or other transport error — close the socket and exit.
                    logger.warning("WS frame receive error; closing connection", exc_info=True)
                    try:
                        await self._ws.close(code=4000, reason="Expected JSON message")
                    except Exception:
                        pass
                    return

                await self._dispatch(data)
        finally:
            # Cancel any in-flight turn task on exit (disconnect or error).
            self._cancel_active_turn()

    async def _dispatch(self, data: dict) -> None:
        """Classify and dispatch a single inbound frame."""
        frame_type: str | None = data.get("type")

        # --- backwards compat: frames with no type are chat turns ---
        if frame_type is None:
            await self._handle_turn(data)
            return

        # --- named chat-turn frame type ---
        if frame_type in CHAT_TURN_FRAME_TYPES:
            await self._handle_turn(data)
            return

        # --- runner-owned frames (detached mode) ---
        if frame_type in RUNNER_FRAME_TYPES:
            handler = self.frame_handlers.get(frame_type)
            if handler is not None:
                try:
                    await handler(data)
                except Exception:
                    logger.warning("WS %r frame handler failed", frame_type, exc_info=True)
            return

        # --- reply frames: resolve a pending future ---
        if frame_type in REPLY_FRAME_TYPES:
            if self.reply_hook is not None:
                try:
                    if await self.reply_hook(data):
                        return
                except Exception:
                    logger.warning("WS %r reply hook failed", frame_type, exc_info=True)
                    return
            request_id: str | None = data.get("request_id")
            if request_id is None:
                logger.debug("WS reply frame %r missing request_id; dropping", frame_type)
                return
            resolved = self.pending_replies.resolve(request_id, data)
            if not resolved:
                logger.debug(
                    "WS reply frame %r for unknown request_id %r; dropping",
                    frame_type,
                    request_id,
                )
            return

        # --- relay announce: register this connection in the per-user registry ---
        if frame_type == RELAY_ANNOUNCE_FRAME_TYPE:
            logger.debug("WS relay capability announced")
            if self.on_relay_announce is not None:
                self.on_relay_announce()
            return

        # --- unknown frame type: log + ignore, keep connection alive ---
        logger.debug("WS unhandled frame type %r; ignoring", frame_type)

    async def _handle_turn(self, data: dict) -> None:
        """Launch the turn handler as a background task (non-blocking).

        If a turn is already in-flight, drop the new frame with a warning.
        The read loop must stay free to receive relay-reply frames; awaiting
        the turn directly would block it.

        In detached mode the frame goes to ``start_turn`` (the turn
        runner) and the router keeps no task.
        """
        if self._start_turn is not None:
            try:
                started = self._start_turn(data)
                if inspect.isawaitable(started):
                    await started
            except Exception:
                logger.exception("Starting a chat turn failed")
            return
        # Reap completed task before checking if one is active.
        if self._active_turn is not None and self._active_turn.done():
            self._active_turn = None

        if self._active_turn is not None:
            logger.warning(
                "WS chat-turn frame arrived while a turn is already in-flight; dropping. "
                "Clients must not send overlapping turns."
            )
            return

        task = asyncio.create_task(self._turn_handler(data))
        task.add_done_callback(self._on_turn_done)
        self._active_turn = task

    def _on_turn_done(self, task: asyncio.Task) -> None:
        """Done-callback attached to every turn task.

        - Cancelled tasks (normal on disconnect) are silently ignored.
        - Tasks that raised an exception are logged at ERROR and a best-effort
          error frame is sent to the client so the crash is never silently
          swallowed.
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        logger.error("Unhandled exception in turn handler", exc_info=exc)
        # Schedule a best-effort error send; the callback itself must not raise.
        asyncio.create_task(self._send_turn_error())

    async def _send_turn_error(self) -> None:
        """Best-effort send of a generic error frame after a turn crash.

        Never raises — the socket may already be closing.
        """
        try:
            await self._ws.send_json(
                {
                    "type": "error",
                    "code": "internal_error",
                    "detail": "An unexpected error occurred processing your request.",
                }
            )
        except Exception:
            pass  # Socket already closed or closing — nothing we can do.

    def _cancel_active_turn(self) -> None:
        """Cancel the active turn task if one is running."""
        if self._active_turn is not None and not self._active_turn.done():
            self._active_turn.cancel()
        self._active_turn = None

    def close(self) -> None:
        """Cancel pending replies and active turn (called on connection teardown)."""
        self._cancel_active_turn()
        self.pending_replies.cancel_all()
