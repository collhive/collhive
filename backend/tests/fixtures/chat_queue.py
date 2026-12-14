"""Drive the chat runner queue from a test.

Production runs a ``ChatRunner`` loop; a test that wants a queued attempt to run
asks the runner under test to claim what is claimable, once, with no loop and no
timers - the claim and the run are the real code.
"""

from __future__ import annotations

from backend.tests.fixtures.waits import idle
from backend.turns.chat_runner import ChatRunner


def queue_runner(turns, run_turn=None, **kwargs) -> ChatRunner:
    """A ``ChatRunner`` over the in-process runner *turns*, not started (no
    loop, no presence row): call ``claim_available()`` on it."""
    from backend.api.chat import run_claimed_turn

    return ChatRunner(turns, run_turn or run_claimed_turn, **kwargs)


async def run_queued(turns, run_turn=None) -> int:
    """Claim and start every queued attempt *turns* has a slot for. Returns how
    many were started; wait for them with ``turns.wait_idle``."""
    return await queue_runner(turns, run_turn).claim_available()


class _Sink:
    """A socket as the intake sees it: ``send_json`` into the viewer's ``send``."""

    def __init__(self, viewer) -> None:
        self._viewer = viewer

    async def send_json(self, frame: dict) -> None:
        await self._viewer.send(frame)

    async def send_text(self, text: str) -> None:  # pragma: no cover - not used by the intake
        raise NotImplementedError


async def intake(turns, maker, user, viewer, frame: dict, *, stop_requested=None) -> None:
    """What the chat endpoint does with a turn frame: run the FRONT of
    the turn - validation, the stored and claimed prompt - and queue the attempt.
    No model is called; ``run_queued(turns)`` is what a runner then does."""
    from backend.api import chat as chat_module

    async with maker() as db:
        await chat_module._process_turn(
            _Sink(viewer),
            user,
            db,
            frame,
            None,
            intake=chat_module.TurnIntake(
                runner=turns, origin=viewer, stop_requested=stop_requested
            ),
        )


async def drain_chat(me=None) -> None:
    """Let everything a socket's turn frames started reach its end: the
    intake tasks queue the attempts, a runner (here: the process's own, driven
    once per round) claims and runs them, until nothing is left to do."""
    import asyncio

    from backend.turns import get_turn_runner

    for _ in range(50):
        intakes = [
            t
            for t in asyncio.all_tasks()
            if t is not me and not t.done() and "_intake_turn" in t.get_coro().__qualname__
        ]
        if intakes:
            await asyncio.wait(intakes)
        started = await run_queued(get_turn_runner())
        await idle(get_turn_runner())
        if not intakes and not started:
            return
