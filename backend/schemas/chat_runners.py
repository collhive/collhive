"""Chat runner presence and the runner queue, as the admin dashboard and the
Admin Assistant read them. Counts, ages and ids only -
never a prompt, a user's text or a conversation's content."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class ChatRunnerOut(BaseModel):
    id: UUID
    # Host and process id of the runner, e.g. ``chat-runner-1:42``.
    label: str
    started_at: datetime
    last_beat_at: datetime
    seconds_since_beat: float
    slots_in_use: int
    cap: int
    # False for a row whose runner stopped beating (a crash; housekeeping
    # deletes it later). Only alive runners count toward capacity.
    alive: bool


class QueuedTurnOut(BaseModel):
    message_id: UUID
    conversation_id: UUID
    waited_seconds: float


class ChatRunnersOverview(BaseModel):
    runners: list[ChatRunnerOut]
    alive_runners: int
    slots_in_use: int
    capacity: int
    # Turns running on a runner right now / waiting for one.
    running_turns: int
    queued_turns: int
    oldest_wait_seconds: float | None
    # The oldest queued turn has waited past CHAT_QUEUE_STALL_SECONDS.
    stalled: bool
    # What /api/health's chat_runner check says.
    healthy: bool
    # The queued turns, oldest first (at most 50).
    queued: list[QueuedTurnOut]
