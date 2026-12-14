"""What the runner queue tells the clients.

The state of a chat turn lives in the database; these helpers only SAY it, on
the bus, to whoever watches: the user's sidebar dot (user channel), the
conversation's ``turn_state`` frame ("Waiting to start…" with why), and the
runners' wake-up. None of them raises - the database already holds the truth, a
missed announcement is repaired by the next read or poll.
"""

from __future__ import annotations

import logging
from uuid import UUID

from backend.bus import BusError, get_bus, queue_channel
from backend.db.constants import ConversationActivity
from backend.services.paused_turns import ClaimedPause
from backend.services.turn_heartbeat import end_turn_attempt
from backend.services.turn_queue import DeadTurns, enqueue_attempt, queued_wait_reason
from backend.turns.frames import activity_frame
from backend.turns.runner import FrameSubscriber, TurnRunner, TurnSnapshot, WaitReason

logger = logging.getLogger(__name__)


async def wake_runners() -> None:
    """Tell every runner listening that a turn was queued (a missed wake-up
    only delays the start: runners also poll)."""
    try:
        await get_bus().publish(queue_channel(), b"1")
    except BusError:
        logger.warning("Waking the chat runners failed; they will find the turn by polling")
    except Exception:
        logger.warning("Waking the chat runners failed", exc_info=True)


async def announce_queued(
    runner: TurnRunner,
    user_id: UUID,
    conversation_id: UUID,
    message_id: UUID,
    turn_id: str | None = None,
) -> None:
    """The attempt waits in the queue: the busy dot, the ``turn_state`` frame
    saying why it waits, and the runners' wake-up."""
    try:
        wait = await queued_wait_reason(user_id)
        runner.publish_user(user_id, activity_frame(conversation_id, ConversationActivity.BUSY))
        await runner.publish(
            user_id,
            conversation_id,
            TurnSnapshot(
                conversation_id=conversation_id,
                status="queued",
                wait_reason=wait,  # type: ignore[arg-type]
                turn_id=turn_id,
                user_message_id=message_id,
            ).frame(),
        )
    except Exception:
        logger.warning("Announcing a queued turn failed", exc_info=True)
    await wake_runners()


async def announce_dead_turns(runner: TurnRunner, outcome: DeadTurns) -> None:
    """Tell the clients what became of turns whose runner died: back in the
    queue ("Waiting to start…"), or ended failed (Continue and Retry)."""
    from backend.services.conversation_activity import conversation_activity

    for dead in outcome.requeued:
        await announce_queued(runner, dead.user_id, dead.conversation_id, dead.message_id)
    for dead in outcome.failed:
        try:
            activity = await conversation_activity(dead.user_id, dead.conversation_id, runner=False)
            runner.publish_user(dead.user_id, activity_frame(dead.conversation_id, activity))
            await runner.publish(
                dead.user_id,
                dead.conversation_id,
                TurnSnapshot(
                    conversation_id=dead.conversation_id,
                    status="idle",
                    user_message_id=dead.message_id,
                ).frame(),
            )
        except Exception:
            logger.warning("Announcing a failed turn failed", exc_info=True)


async def queue_resumed_turn(
    runner: TurnRunner,
    user_id: UUID,
    claimed: ClaimedPause,
    answer: str | None,
    origin: FrameSubscriber | None,
) -> bool:
    """Put the new attempt of a claimed paused turn on the runner queue: the answer already took the
    turn atomically
    (``paused`` -> ``queued`` under a fresh claim), the checkpoint is on the
    prompt, so all a runner needs is how it was answered. The sender follows the
    conversation; the frames of the first attempt carried a turn id and the
    resumed one keeps it. True when queued; otherwise the attempt is ended
    keeping its checkpoint, so the prompt offers Continue."""
    request = {
        "kind": "paused",
        "detailed_view": False,
        "debug": False,
        "skill_id": None,
        "client_turn_id": claimed.pause.turn_id if claimed.pause is not None else None,
        "answer": answer,
    }
    try:
        if origin is not None:
            await runner.watch(user_id, claimed.conversation_id, origin)
        if await enqueue_attempt(claimed.message_id, claimed.claim, request):
            await announce_queued(
                runner,
                user_id,
                claimed.conversation_id,
                claimed.message_id,
                request["client_turn_id"],
            )
            return True
    except Exception:
        logger.exception("Queueing the resumed turn of %s failed", claimed.conversation_id)
    logger.warning(
        "Could not queue the resumed turn of %s; it offers Continue", claimed.conversation_id
    )
    await end_turn_attempt(claimed.message_id, claimed.claim, keep_checkpoint=True)
    return False


__all__ = [
    "WaitReason",
    "announce_dead_turns",
    "announce_queued",
    "queue_resumed_turn",
    "wake_runners",
]
