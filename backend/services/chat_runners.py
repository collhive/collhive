"""Chat runner presence and the queue's overview.

Each chat runner (a ``PROCESS_ROLE=all`` process's in-process one, or a
``chat`` worker) owns one ``chat_runners`` row: id, a host/process label, when
it started, a heartbeat every ``CHAT_RUNNER_HEARTBEAT_INTERVAL_SECONDS``, its
slots in use and its cap. A runner is ALIVE while its heartbeat is younger than
``CHAT_RUNNER_DEAD_AFTER_SECONDS``, by the DATABASE's clock (replicas with
skewed clocks agree). The row is transient presence, not a record: a runner
deletes its own on a clean stop, housekeeping deletes stale ones.

From these rows and the queue (``messages`` rows ``queued``, request stored) any
process answers, with no memory of the runners themselves: is any runner alive
(``alive_runner_count``), why a queued turn waits (``turn_queue.queued_wait_reason``),
and what the admin dashboard, ``/api/health`` and the Admin Assistant show
(``runner_overview``).

Every function opens a session of its own and commits at once, so a presence
write never shares the turn's session or holds a connection past its statement.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

import sqlalchemy as sa

from backend.constants import (
    CHAT_QUEUE_STALL_SECONDS,
    CHAT_RUNNER_DEAD_AFTER_SECONDS,
    CHAT_RUNNER_REAP_AFTER_SECONDS,
)
from backend.db.constants import TurnStatus
from backend.db.models.conversations import Message
from backend.db.models.platform import ChatRunnerRow
from backend.services._session import session
from backend.services.turn_queue import oldest_claimable_wait


def _alive_clause():
    return ChatRunnerRow.heartbeat_at >= sa.func.clock_timestamp() - timedelta(
        seconds=CHAT_RUNNER_DEAD_AFTER_SECONDS
    )


async def register_runner(runner_id: UUID, label: str, cap: int) -> None:
    """Insert (or refresh) this runner's presence row."""
    async with session() as db:
        await db.execute(
            sa.text(
                "INSERT INTO chat_runners (id, label, started_at, heartbeat_at, slots_in_use, cap) "
                "VALUES (:id, :label, clock_timestamp(), clock_timestamp(), 0, :cap) "
                "ON CONFLICT (id) DO UPDATE SET label = :label, cap = :cap, "
                "heartbeat_at = clock_timestamp()"
            ),
            {"id": runner_id, "label": label, "cap": cap},
        )
        await db.commit()


async def beat_runner(runner_id: UUID, slots_in_use: int, cap: int, label: str) -> None:
    """Stamp the heartbeat and the slots in use. Re-creates the row when it was
    reaped (a runner that was starved for a while is back)."""
    async with session() as db:
        await db.execute(
            sa.text(
                "INSERT INTO chat_runners (id, label, started_at, heartbeat_at, slots_in_use, cap) "
                "VALUES (:id, :label, clock_timestamp(), clock_timestamp(), :used, :cap) "
                "ON CONFLICT (id) DO UPDATE SET heartbeat_at = clock_timestamp(), "
                "slots_in_use = :used, cap = :cap"
            ),
            {"id": runner_id, "label": label, "used": slots_in_use, "cap": cap},
        )
        await db.commit()


async def deregister_runner(runner_id: UUID) -> None:
    async with session() as db:
        await db.execute(sa.delete(ChatRunnerRow).where(ChatRunnerRow.id == runner_id))
        await db.commit()


async def reap_stale_runners() -> int:
    """Delete rows whose heartbeat is older than ``CHAT_RUNNER_REAP_AFTER_SECONDS``
    (housekeeping). Returns how many."""
    async with session() as db:
        result = await db.execute(
            sa.delete(ChatRunnerRow).where(
                ChatRunnerRow.heartbeat_at
                < sa.func.clock_timestamp() - timedelta(seconds=CHAT_RUNNER_REAP_AFTER_SECONDS)
            )
        )
        await db.commit()
        return result.rowcount or 0


async def alive_runner_count() -> int:
    async with session() as db:
        return (
            await db.execute(
                sa.select(sa.func.count()).select_from(ChatRunnerRow).where(_alive_clause())
            )
        ).scalar_one()


@dataclass(frozen=True)
class RunnerInfo:
    id: UUID
    label: str
    started_at: datetime
    heartbeat_at: datetime
    seconds_since_beat: float
    slots_in_use: int
    cap: int
    alive: bool


@dataclass(frozen=True)
class QueuedTurnInfo:
    """A queued turn as the dashboard shows it: no content, no user text."""

    message_id: UUID
    conversation_id: UUID
    waited_seconds: float


@dataclass(frozen=True)
class RunnerOverview:
    runners: list[RunnerInfo]
    alive_count: int
    slots_in_use: int
    capacity: int
    running_turns: int
    queued_turns: int
    oldest_wait_seconds: float | None
    queued: list[QueuedTurnInfo]
    stalled: bool

    @property
    def healthy(self) -> bool:
        """Health's ``chat_runner`` check: a runner is alive and the oldest
        queued turn has not waited past ``CHAT_QUEUE_STALL_SECONDS``."""
        return self.alive_count > 0 and not self.stalled


QUEUED_LIST_LIMIT = 50


async def runner_overview() -> RunnerOverview:
    async with session() as db:
        rows = (
            await db.execute(
                sa.select(
                    ChatRunnerRow.id,
                    ChatRunnerRow.label,
                    ChatRunnerRow.started_at,
                    ChatRunnerRow.heartbeat_at,
                    sa.func.extract(
                        "epoch", sa.func.clock_timestamp() - ChatRunnerRow.heartbeat_at
                    ).label("age"),
                    ChatRunnerRow.slots_in_use,
                    ChatRunnerRow.cap,
                    _alive_clause().label("alive"),
                ).order_by(ChatRunnerRow.started_at, ChatRunnerRow.id)
            )
        ).all()
        queued_where = (
            Message.role == "user",
            Message.turn_status == TurnStatus.QUEUED.value,
            Message.turn_request.is_not(None),
            Message.heartbeat_ended.is_(False),
        )
        wait = sa.func.extract(
            "epoch",
            sa.func.clock_timestamp()
            - sa.func.coalesce(Message.turn_queued_at, Message.created_at),
        )
        queued_count, oldest = (
            await db.execute(sa.select(sa.func.count(), sa.func.max(wait)).where(*queued_where))
        ).one()
        queued_rows = (
            await db.execute(
                sa.select(Message.id, Message.conversation_id, wait.label("waited"))
                .where(*queued_where)
                .order_by(sa.func.coalesce(Message.turn_queued_at, Message.created_at))
                .limit(QUEUED_LIST_LIMIT)
            )
        ).all()
        from backend.services.chat_turn import get_user_running_turns_limit

        user_limit = await get_user_running_turns_limit()
        claimable_wait = await oldest_claimable_wait(db, user_limit)
        running = (
            await db.execute(
                sa.select(sa.func.count()).where(
                    Message.role == "user",
                    Message.turn_status == TurnStatus.RUNNING.value,
                    Message.heartbeat_ended.is_(False),
                    Message.turn_runner_id.is_not(None),
                )
            )
        ).scalar_one()
    runners = [
        RunnerInfo(
            id=r.id,
            label=r.label,
            started_at=r.started_at,
            heartbeat_at=r.heartbeat_at,
            seconds_since_beat=float(r.age),
            slots_in_use=r.slots_in_use,
            cap=r.cap,
            alive=bool(r.alive),
        )
        for r in rows
    ]
    alive = [r for r in runners if r.alive]
    oldest_wait = float(oldest) if oldest is not None else None
    return RunnerOverview(
        runners=runners,
        alive_count=len(alive),
        slots_in_use=sum(r.slots_in_use for r in alive),
        capacity=sum(r.cap for r in alive),
        running_turns=running,
        queued_turns=queued_count,
        oldest_wait_seconds=oldest_wait,
        queued=[
            QueuedTurnInfo(
                message_id=q.id, conversation_id=q.conversation_id, waited_seconds=float(q.waited)
            )
            for q in queued_rows
        ],
        # Only a turn a runner COULD take counts: one waiting behind its user's own
        # running-turns limit is working as designed.
        stalled=claimable_wait is not None and float(claimable_wait) > CHAT_QUEUE_STALL_SECONDS,
    )


async def get_runners_overview():
    """``runner_overview`` as the response schema (the REST route and the Admin
    Assistant tool)."""
    from backend.schemas.chat_runners import ChatRunnerOut, ChatRunnersOverview, QueuedTurnOut

    o = await runner_overview()
    return ChatRunnersOverview(
        runners=[
            ChatRunnerOut(
                id=r.id,
                label=r.label,
                started_at=r.started_at,
                last_beat_at=r.heartbeat_at,
                seconds_since_beat=round(r.seconds_since_beat, 1),
                slots_in_use=r.slots_in_use,
                cap=r.cap,
                alive=r.alive,
            )
            for r in o.runners
        ],
        alive_runners=o.alive_count,
        slots_in_use=o.slots_in_use,
        capacity=o.capacity,
        running_turns=o.running_turns,
        queued_turns=o.queued_turns,
        oldest_wait_seconds=(
            round(o.oldest_wait_seconds, 1) if o.oldest_wait_seconds is not None else None
        ),
        stalled=o.stalled,
        healthy=o.healthy,
        queued=[
            QueuedTurnOut(
                message_id=q.message_id,
                conversation_id=q.conversation_id,
                waited_seconds=round(q.waited_seconds, 1),
            )
            for q in o.queued
        ],
    )
