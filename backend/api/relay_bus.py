"""The local MCP relay across processes (the shared bus that
``relay_registry.py`` deferred).

The user's desktop app holds a WebSocket on ONE process (``relay_registry``).
A turn that needs a local tool may run on another. The exchange is two-phase,
as control messages on the user's channel of the bus (sealed with the user's
key), so a call is dispatched by exactly ONE holder and never after the
requester gave up:

1. the requester sends ``local_dispatch_request`` - NO parameters - and waits
   ``BUS_RELAY_PRESENCE_TIMEOUT_SECONDS`` for any process holding the desktop to
   answer ``relay_accepted`` with its process id. Nobody accepting means no
   desktop anywhere: the turn pauses. A late accept finds the
   requester gone and nothing was sent, so nothing ran;
2. it sends ``local_dispatch_go`` with the sealed parameters, addressed to the
   FIRST acceptor only; a holder dispatches only on a ``go`` addressed to it;
3. while the desktop call is open the holder sends ``relay_alive`` every
   ``BUS_RELAY_KEEPALIVE_SECONDS`` and finally ``relay_result``. The requester
   treats ``BUS_RELAY_KEEPALIVE_MISSES`` silent intervals as "result lost" (the
   holder died), the same answer a desktop that drops mid-call gives.

Once ``go`` is sent the requester never pauses: the outcome is the result, a
tool error, or "result lost - not sent again".

``relay_probe`` asks only whether anyone holds the desktop (a turn that just
paused for it checks that it did not connect in the meantime).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

from backend.api.relay_registry import RelayConnection, relay_registry
from backend.constants import (
    BUS_RELAY_KEEPALIVE_MISSES,
    BUS_RELAY_KEEPALIVE_SECONDS,
    BUS_RELAY_PRESENCE_TIMEOUT_SECONDS,
    CALL_DESKTOP_LOST_RESULT,
    LOCAL_DISPATCH_TIMEOUT_SECONDS,
)
from backend.turns.runner import TurnRunner

logger = logging.getLogger(__name__)

OP_REQUEST = "local_dispatch_request"
OP_GO = "local_dispatch_go"
OP_PROBE = "relay_probe"
OP_ACCEPTED = "relay_accepted"
OP_ALIVE = "relay_alive"
OP_RESULT = "relay_result"

# What the holder's process does on a ``go``: run the call on the desktop
# connection and return its result dict (raises like a local dispatch does).
Forward = Callable[[RelayConnection, dict[str, Any]], Awaitable[dict]]

# How much longer than the desktop call's own timeout the requester waits.
_RESULT_SLACK_SECONDS = 15.0
# How long a holder that accepted waits for the ``go`` before forgetting it.
_GO_WAIT_SECONDS = 10.0


class RelayError(Exception):
    """The desktop answered the call with an error (``message``)."""


class RelayNotSent(Exception):
    """The desktop's connection was gone before the call was sent."""


def lost_result() -> dict:
    """The answer for a call whose outcome is unknown: sent, never repeated."""
    return {"isError": True, "content": [{"type": "text", "text": CALL_DESKTOP_LOST_RESULT}]}


_installed: dict[int, TurnRunner] = {}


def install(runner: TurnRunner, forward: Forward) -> None:
    """Make *runner*'s process answer relay requests for desktops it holds
    (idempotent per runner)."""
    if _installed.get(id(runner)) is runner:
        return
    _installed[id(runner)] = runner
    pending: dict[tuple[UUID, str], asyncio.TimerHandle] = {}

    async def _on_request(user_id: UUID, msg: dict[str, Any]) -> None:
        rid = msg.get("rid")
        if relay_registry.get_active(str(user_id)) is None or not isinstance(rid, str):
            return  # not the process holding this user's desktop
        runner.send_user_control(
            user_id, {"op": OP_ACCEPTED, "rid": f"{rid}:a", "pid": runner.process_id}
        )
        loop = asyncio.get_running_loop()
        pending[(user_id, rid)] = loop.call_later(
            _GO_WAIT_SECONDS, pending.pop, (user_id, rid), None
        )

    async def _on_probe(user_id: UUID, msg: dict[str, Any]) -> None:
        rid = msg.get("rid")
        if relay_registry.get_active(str(user_id)) is not None and isinstance(rid, str):
            runner.send_user_control(
                user_id, {"op": OP_ACCEPTED, "rid": f"{rid}:a", "pid": runner.process_id}
            )

    async def _on_go(user_id: UUID, msg: dict[str, Any]) -> None:
        rid = msg.get("rid")
        if msg.get("to") != runner.process_id or not isinstance(rid, str):
            return  # addressed to another holder
        timer = pending.pop((user_id, rid), None)
        if timer is None:
            return  # never accepted here, or too late: nothing is dispatched
        timer.cancel()
        conn = relay_registry.get_active(str(user_id))
        key = f"{rid}:r"
        if conn is None:
            runner.send_user_control(
                user_id, {"op": OP_RESULT, "rid": key, "not_sent": "the desktop is gone"}
            )
            return

        async def _keepalive() -> None:
            while True:
                await asyncio.sleep(BUS_RELAY_KEEPALIVE_SECONDS)
                runner.send_user_control(user_id, {"op": OP_ALIVE, "rid": key})

        alive = asyncio.create_task(_keepalive())
        answer: dict[str, Any]
        try:
            answer = {"result": await forward(conn, msg.get("params") or {})}
        except RelayNotSent as exc:
            # The connection is dead: nothing is routed to it again.
            relay_registry.deregister(str(user_id), conn)
            answer = {"not_sent": str(exc)}
        except RelayError as exc:
            answer = {"error": str(exc)}
        except Exception as exc:
            logger.warning("A relayed local call failed on the desktop's process", exc_info=True)
            answer = {"error": str(exc)}
        finally:
            alive.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await alive
        runner.send_user_control(user_id, {"op": OP_RESULT, "rid": key, **answer})

    runner.register_user_control(OP_REQUEST, _on_request)
    runner.register_user_control(OP_PROBE, _on_probe)
    runner.register_user_control(OP_GO, _on_go)


async def probe(runner: TurnRunner, user_id: UUID) -> bool:
    """True when some process holds the user's desktop."""
    rid = uuid4().hex
    accepted = runner.expect_reply(f"{rid}:a", user_id)
    holder = ("relay", rid)
    try:
        await runner.pin_user(user_id, holder)
        runner.send_user_control(user_id, {"op": OP_PROBE, "rid": rid})
        await asyncio.wait_for(accepted, BUS_RELAY_PRESENCE_TIMEOUT_SECONDS)
        return True
    except TimeoutError:
        return False
    finally:
        runner.forget_reply(f"{rid}:a")
        await runner.unpin_user(user_id, holder)


async def request(runner: TurnRunner, user_id: UUID, params: dict[str, Any]) -> dict | None:
    """Run a local tool call on the desktop another process holds. Returns the
    call's result dict (the "result lost" answer included); None when no process
    holds a desktop (nobody accepted within the presence timeout - nothing was
    sent). Raises ``RelayError`` when the desktop answered with an error."""
    rid = uuid4().hex
    accepted = runner.expect_reply(f"{rid}:a", user_id)
    results = runner.expect_stream(f"{rid}:r", user_id)
    holder = ("relay", rid)
    try:
        await runner.pin_user(user_id, holder)
        runner.send_user_control(user_id, {"op": OP_REQUEST, "rid": rid})
        try:
            acceptance = await asyncio.wait_for(accepted, BUS_RELAY_PRESENCE_TIMEOUT_SECONDS)
        except TimeoutError:
            return None
        runner.send_user_control(
            user_id, {"op": OP_GO, "rid": rid, "to": acceptance.get("pid"), "params": params}
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + LOCAL_DISPATCH_TIMEOUT_SECONDS + _RESULT_SLACK_SECONDS
        silence = BUS_RELAY_KEEPALIVE_SECONDS * BUS_RELAY_KEEPALIVE_MISSES
        while True:
            remaining = deadline - loop.time()
            try:
                answer = await asyncio.wait_for(results.get(), min(silence, max(remaining, 0.0)))
            except TimeoutError:
                # The holder fell silent (died) or the call outlasted every bound:
                # it was sent and is not sent again.
                logger.warning("A relayed local call went silent; its result is lost")
                return lost_result()
            if answer.get("op") == OP_ALIVE:
                continue
            break
    finally:
        runner.forget_reply(f"{rid}:a")
        runner.forget_reply(f"{rid}:r")
        await runner.unpin_user(user_id, holder)
    if "not_sent" in answer:
        return lost_result()
    if "error" in answer:
        raise RelayError(str(answer["error"]))
    return answer.get("result") or {}
