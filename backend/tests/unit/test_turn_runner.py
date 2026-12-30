"""The in-process turn runner: registry, fan-out, Stop,
the capacity queue, the soft-limit reply and the shutdown drain. Hermetic: the
turn bodies are scripted coroutines - no database."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from unittest.mock import patch

import pytest

from backend import constants
from backend.db.constants import ConversationActivity
from backend.tests.fixtures.waits import idle, until
from backend.turns import (
    InProcessTurnRunner,
    RunnerClosingError,
    TurnAddress,
    TurnContext,
    TurnInProgressError,
    TurnRequest,
)


@pytest.fixture(autouse=True)
def _no_database_for_the_closing_activity():
    """Hermetic file: a body that stored a prompt but set no outcome makes the
    runner read the closing activity from the database - none here. Yields the
    notifications the runner asked for (``notify_turn``'s arguments) instead of sending them."""

    async def _none(*_args, **_kwargs):
        return None

    notified: list[tuple] = []

    async def _notify(user_id, conversation_id, kind, persona_name):
        notified.append((user_id, conversation_id, kind.value, persona_name))
        return 0

    with (
        patch("backend.services.conversation_activity.conversation_activity", _none),
        # a Stop for a conversation this runner has no turn for asks the
        # database whether another process runs one - none here.
        patch("backend.services.active_turns.read_live_turn", _none),
        patch("backend.services.push_notifications.notify_turn", _notify),
    ):
        yield notified


class Viewer:
    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.dead = False

    async def send(self, frame: dict) -> None:
        if self.dead:
            raise RuntimeError("closed")
        self.frames.append(frame)

    def states(self) -> list[str]:
        return [f["status"] for f in self.frames if f["type"] == "turn_state"]


def request(user: uuid.UUID, conv: uuid.UUID | None, viewer: Viewer, body) -> TurnRequest:
    return TurnRequest(user_id=user, conversation_id=conv, origin=viewer, body=body)


def gated(gate: asyncio.Event, *, limit: int = 5, frames: list[dict] | None = None):
    async def body(ctx: TurnContext) -> None:
        ctx.bind_prompt(uuid.uuid4(), uuid.uuid4(), "turn-1")
        await ctx.acquire_slot(limit)
        for frame in frames or []:
            await ctx.send(frame)
        await gate.wait()

    return body


# --- registry and fan-out ----------------------------------------------------------


@pytest.mark.asyncio
async def test_frames_reach_the_origin_and_every_watcher_and_a_dead_one_is_dropped():
    runner = InProcessTurnRunner(4)
    user, conv = uuid.uuid4(), uuid.uuid4()
    origin, watcher, dying = Viewer(), Viewer(), Viewer()
    gate = asyncio.Event()
    runner.start(request(user, conv, origin, gated(gate, frames=[{"type": "text_chunk"}])))
    await runner.watch(user, conv, watcher)
    await runner.watch(user, conv, dying)
    await until(lambda: runner.snapshot(user, conv).status == "running")
    # (Text chunks are coalesced on the bus: wait for the body's first one to be
    # delivered before the next is sent, or the two would travel as one.)
    await until(lambda: len([f for f in dying.frames if f["type"] == "text_chunk"]) == 1)
    dying.dead = True

    # Send through the live turn's own context: a later frame skips the dead viewer.
    turn = next(iter(runner._turns))
    await turn.send({"type": "text_chunk", "content": "x"})
    # The watcher saw both chunks (the body's and this one - delivery is through
    # the bus, so a moment later); the dead viewer stopped receiving and was
    # dropped, and the turn did not notice.
    await until(lambda: len([f for f in watcher.frames if f["type"] == "text_chunk"]) == 2)
    await until(lambda: dying not in runner._watchers.get((user, conv), []))
    assert len([f for f in dying.frames if f["type"] == "text_chunk"]) == 1
    assert dying not in runner._watchers.get(conv, [])
    gate.set()
    await idle(runner)
    # The end is told to the watchers.
    assert origin.states()[-1] == "idle" and watcher.states()[-1] == "idle"


@pytest.mark.asyncio
async def test_a_watcher_is_told_the_state_of_the_turn_and_no_text():
    runner = InProcessTurnRunner(4)
    user, conv = uuid.uuid4(), uuid.uuid4()
    gate, wrote = asyncio.Event(), asyncio.Event()

    async def body(ctx: TurnContext) -> None:
        ctx.bind_prompt(uuid.uuid4(), uuid.uuid4(), "turn-7")
        await ctx.acquire_slot(5)
        wrote.set()
        await gate.wait()

    runner.start(request(user, conv, Viewer(), body))
    await wrote.wait()
    snap = await runner.watch(user, conv, Viewer())
    # No partial text is kept: a late joiner is told "writing…" by the
    # state and then follows the frames; the answer arrives whole.
    assert (snap.status, snap.turn_id) == ("running", "turn-7")
    assert snap.frame()["type"] == "turn_state" and snap.frame()["text"] == ""
    gate.set()
    await idle(runner)
    assert runner.snapshot(user, conv).status == "idle"


@pytest.mark.asyncio
async def test_the_kept_text_is_exactly_the_published_chunks_and_a_reset_clears_it():
    """The turn keeps the text it PUBLISHED (what a client on screen
    has), in the snapshot's `text`; a `stream_reset` discards it."""
    runner = InProcessTurnRunner(4)
    user, conv = uuid.uuid4(), uuid.uuid4()
    gate, step = asyncio.Event(), asyncio.Event()
    proceed = asyncio.Event()

    async def body(ctx: TurnContext) -> None:
        ctx.bind_prompt(uuid.uuid4(), uuid.uuid4(), "turn-9")
        await ctx.acquire_slot(5)
        # A held-back preamble is never sent as a frame, so it is never kept; a
        # trace frame and the like carry no text either.
        await ctx.send({"type": "trace_event", "content": "not answer text"})
        await ctx.send(
            {"type": "text_chunk", "turn_id": "turn-9", "content": "Hello ", "offset": 0}
        )
        await ctx.send(
            {"type": "text_chunk", "turn_id": "turn-9", "content": "w\u00f6rld", "offset": 6}
        )
        step.set()
        await proceed.wait()
        await ctx.send({"type": "stream_reset", "turn_id": "turn-9", "reason": "model_error"})
        await ctx.send({"type": "text_chunk", "turn_id": "turn-9", "content": "again", "offset": 0})
        await gate.wait()

    runner.start(request(user, conv, Viewer(), body))
    await step.wait()
    snap = runner.snapshot(user, conv)
    assert snap.text == "Hello w\u00f6rld"
    assert snap.frame()["text"] == "Hello w\u00f6rld"
    proceed.set()
    await until(lambda: runner.snapshot(user, conv).text == "again")
    gate.set()
    await idle(runner)


@pytest.mark.asyncio
async def test_a_preamble_the_streamer_holds_back_is_never_kept():
    """Text before a tool call is held back to 120 characters, so a
    short one is never published and never kept - the kept text is what a client
    on screen has, nothing more."""
    from pydantic_ai.messages import PartStartEvent, TextPart, ToolCallPart

    from backend.agents.llm import FinalTextStreamer

    runner = InProcessTurnRunner(4)
    user, conv = uuid.uuid4(), uuid.uuid4()
    gate, done = asyncio.Event(), asyncio.Event()

    async def body(ctx: TurnContext) -> None:
        ctx.bind_prompt(uuid.uuid4(), uuid.uuid4(), "turn-3")
        await ctx.acquire_slot(5)
        offset = 0

        async def cb(text: str) -> None:
            nonlocal offset
            await ctx.send(
                {"type": "text_chunk", "turn_id": "turn-3", "content": text, "offset": offset}
            )
            offset += len(text)

        async def events():
            yield PartStartEvent(index=0, part=TextPart(content="Let me look that up."))
            yield PartStartEvent(index=1, part=ToolCallPart(tool_name="t", args={}))

        await FinalTextStreamer(cb)(None, events())
        done.set()
        await gate.wait()

    runner.start(request(user, conv, Viewer(), body))
    await done.wait()
    assert runner.snapshot(user, conv).text == ""
    gate.set()
    await idle(runner)


@pytest.mark.asyncio
async def test_a_queued_turn_has_no_text_and_a_finished_one_has_no_snapshot():
    runner = InProcessTurnRunner(1)
    user, other, conv, conv2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    gate = asyncio.Event()
    running = gated(gate, frames=[{"type": "text_chunk", "content": "abc", "offset": 0}])
    runner.start(request(user, conv, Viewer(), running))
    await until(lambda: runner.snapshot(user, conv).status == "running")
    runner.start(request(other, conv2, Viewer(), gated(gate)))
    await until(lambda: runner.snapshot(other, conv2).status == "queued")
    assert runner.snapshot(user, conv).text == "abc"
    assert runner.snapshot(other, conv2).text == ""
    assert runner.snapshot(other, conv2).frame()["text"] == ""
    gate.set()
    await idle(runner)
    assert runner.snapshot(user, conv).text == ""


@pytest.mark.asyncio
async def test_one_turn_at_a_time_per_conversation():
    runner = InProcessTurnRunner(4)
    user, conv = uuid.uuid4(), uuid.uuid4()
    gate = asyncio.Event()
    runner.start(request(user, conv, Viewer(), gated(gate)))
    with pytest.raises(TurnInProgressError):
        runner.start(request(user, conv, Viewer(), gated(gate)))
    gate.set()
    await idle(runner)
    # Free again once it ended.
    runner.start(request(user, conv, Viewer(), gated(gate)))
    await idle(runner)


@pytest.mark.asyncio
async def test_a_new_conversation_is_registered_once_its_id_is_bound():
    runner = InProcessTurnRunner(4)
    user, conv = uuid.uuid4(), uuid.uuid4()
    gate, bound = asyncio.Event(), asyncio.Event()

    async def body(ctx: TurnContext) -> None:
        ctx.bind_conversation(conv)
        bound.set()
        await gate.wait()

    origin = Viewer()
    runner.start(request(user, None, origin, body))
    await bound.wait()
    assert runner.snapshot(user, conv).status == "queued"
    with pytest.raises(TurnInProgressError):
        runner.start(request(user, conv, Viewer(), gated(gate)))
    gate.set()
    await idle(runner)


@pytest.mark.asyncio
async def test_a_body_that_raises_tells_the_viewers_and_frees_its_slot():
    runner = InProcessTurnRunner(1)
    user, conv = uuid.uuid4(), uuid.uuid4()
    viewer = Viewer()

    async def body(ctx: TurnContext) -> None:
        await ctx.acquire_slot(5)
        raise RuntimeError("boom")

    runner.start(request(user, conv, viewer, body))
    await idle(runner)
    assert [f["code"] for f in viewer.frames if f["type"] == "error"] == ["internal_error"]
    assert runner.running_count == 0


# --- Stop --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_cancels_the_turn_for_its_owner_only():
    runner = InProcessTurnRunner(4)
    user, other, conv = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    seen: dict[str, Any] = {}

    async def body(ctx: TurnContext) -> None:
        ctx.bind_prompt(uuid.uuid4(), claim, "t")
        await ctx.acquire_slot(5)
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            seen["stop_requested"] = ctx.stop_requested
            raise

    claim = uuid.uuid4()
    runner.start(request(user, conv, Viewer(), body))
    await until(lambda: runner.snapshot(user, conv).status == "running")
    assert await runner.stop(TurnAddress(conv), requested_by=other) is False
    assert await runner.stop(TurnAddress(conv, uuid.uuid4()), requested_by=user) is False
    assert await runner.stop(TurnAddress(uuid.uuid4()), requested_by=user) is False
    assert await runner.stop(TurnAddress(conv, claim), requested_by=user) is True
    assert await runner.stop(TurnAddress(conv), requested_by=user) is True  # idempotent
    await idle(runner)
    assert seen == {"stop_requested": True}
    assert runner.running_count == 0
    assert await runner.stop(TurnAddress(conv), requested_by=user) is False  # nothing left


@pytest.mark.asyncio
async def test_stop_removes_a_queued_turn_from_the_queue():
    runner = InProcessTurnRunner(1)
    user, a, b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    gate = asyncio.Event()
    runner.start(request(user, a, Viewer(), gated(gate)))
    await until(lambda: runner.running_count == 1)
    queued_viewer = Viewer()
    runner.start(request(user, b, queued_viewer, gated(gate)))
    await until(lambda: runner.queued_count == 1)
    assert await runner.stop(TurnAddress(b), requested_by=user) is True
    # The turn leaves the queue first and the runner forgets it (its snapshot says idle) once
    # its task has unwound: wait for the state the test asserts, not for the queue alone.
    await until(lambda: runner.snapshot(user, b).status == "idle")
    assert runner.queued_count == 0
    # A's slot is untouched, and when it frees nobody starts in its place.
    assert runner.running_count == 1
    gate.set()
    await idle(runner)
    assert runner.running_count == 0
    assert "running" not in queued_viewer.states()


# --- capacity ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_process_cap_queues_fifo_and_starts_as_slots_free():
    runner = InProcessTurnRunner(2)
    users = [uuid.uuid4() for _ in range(4)]
    convs = [uuid.uuid4() for _ in range(4)]
    gates = [asyncio.Event() for _ in range(4)]
    viewers = [Viewer() for _ in range(4)]
    for i in range(4):
        runner.start(request(users[i], convs[i], viewers[i], gated(gates[i])))
        await asyncio.sleep(0)
    await until(lambda: runner.running_count == 2 and runner.queued_count == 2)
    await until(lambda: [v.states() for v in viewers[2:]] == [["queued"], ["queued"]])
    assert runner.snapshot(users[2], convs[2]).wait_reason == "capacity"
    gates[0].set()
    await until(lambda: runner.snapshot(users[2], convs[2]).status == "running")
    # In order: the third started, the fourth still waits.
    assert runner.snapshot(users[3], convs[3]).status == "queued"
    gates[1].set()
    await until(lambda: runner.snapshot(users[3], convs[3]).status == "running")
    for g in gates:
        g.set()
    await idle(runner)
    assert viewers[3].states()[:2] == ["queued", "running"]
    assert (runner.running_count, runner.queued_count) == (0, 0)


@pytest.mark.asyncio
async def test_the_per_user_limit_queues_only_that_users_turns():
    runner = InProcessTurnRunner(10)
    user, other = uuid.uuid4(), uuid.uuid4()
    convs = [uuid.uuid4() for _ in range(4)]
    gates = [asyncio.Event() for _ in range(4)]
    viewers = [Viewer() for _ in range(4)]
    runner.start(request(user, convs[0], viewers[0], gated(gates[0], limit=2)))
    runner.start(request(user, convs[1], viewers[1], gated(gates[1], limit=2)))
    await until(lambda: runner.running_for(user) == 2)
    runner.start(request(user, convs[2], viewers[2], gated(gates[2], limit=2)))
    runner.start(request(other, convs[3], viewers[3], gated(gates[3], limit=2)))
    await until(lambda: runner.queued_count == 1)
    await until(lambda: runner.snapshot(other, convs[3]).status == "running")
    assert runner.snapshot(user, convs[2]).wait_reason == "user_limit"
    assert runner.snapshot(user, convs[2]).frame()["wait_reason"] == "user_limit"
    # Another user's turn was not held up; this user's waits for one of their own.
    assert runner.running_count == 3
    gates[0].set()
    await until(lambda: runner.snapshot(user, convs[2]).status == "running")
    for g in gates:
        g.set()
    await idle(runner)
    assert runner.running_for(user) == 0


# --- a paused turn releases its slot ----------------------------------------------


@pytest.mark.asyncio
async def test_a_paused_turn_frees_its_slot_and_its_conversation_at_once():
    """`pause` gives back the slot and the per-user count
    before the task has even ended, and the conversation takes its next attempt
    while the old task is still winding down."""
    runner = InProcessTurnRunner(1)
    user, conv = uuid.uuid4(), uuid.uuid4()
    origin = Viewer()
    wind_down, second_gate, paused = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def pausing(ctx: TurnContext) -> None:
        ctx.bind_conversation(conv)
        await ctx.acquire_slot(5)
        ctx.pause("tool_limit")
        paused.set()
        await wind_down.wait()  # the task lingers after pausing

    runner.start(request(user, conv, origin, pausing))
    await paused.wait()
    assert runner.running_count == 0 and runner.running_for(user) == 0
    assert runner.snapshot(user, conv).status == "idle"
    # The next attempt of the SAME conversation starts, and takes the free slot.
    runner.start(request(user, conv, Viewer(), gated(second_gate)))
    await until(lambda: runner.snapshot(user, conv).status == "running")
    assert runner.running_count == 1
    wind_down.set()
    second_gate.set()
    await idle(runner)
    # The pausing turn ends with a `paused` state, not `idle`; its origin keeps
    # following the conversation (it also sees the next attempt's frames).
    states = [(f["status"], f["wait_reason"]) for f in origin.frames if f["type"] == "turn_state"]
    assert ("paused", "tool_limit") in states


@pytest.mark.asyncio
async def test_a_paused_turn_cannot_be_stopped_by_the_runner():
    runner = InProcessTurnRunner(2)
    user, conv = uuid.uuid4(), uuid.uuid4()
    gate, paused = asyncio.Event(), asyncio.Event()

    async def pausing(ctx: TurnContext) -> None:
        ctx.bind_conversation(conv)
        await ctx.acquire_slot(5)
        ctx.pause("desktop")
        paused.set()
        await gate.wait()

    runner.start(request(user, conv, Viewer(), pausing))
    await paused.wait()
    assert await runner.stop(TurnAddress(conv), requested_by=user) is False
    gate.set()
    await idle(runner)


@pytest.mark.asyncio
async def test_publish_reaches_the_watchers_of_that_user_only():
    runner = InProcessTurnRunner(2)
    me, other, conv = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    mine, theirs, asker = Viewer(), Viewer(), Viewer()
    await runner.watch(me, conv, mine)
    await runner.watch(me, conv, asker)
    await runner.watch(other, conv, theirs)
    await runner.publish(me, conv, {"type": "error"}, exclude=asker)
    await until(lambda: [f["type"] for f in mine.frames] == ["error"])
    await asyncio.sleep(0.05)
    assert asker.frames == [] and theirs.frames == []


@pytest.mark.asyncio
async def test_shutdown_lets_a_turn_finish_inside_the_drain_and_cancels_the_rest():
    runner = InProcessTurnRunner(4)
    user = uuid.uuid4()
    saved: list[str] = []

    async def quick(ctx: TurnContext) -> None:
        await ctx.acquire_slot(5)
        await asyncio.sleep(0.05)
        saved.append("quick saved")

    cancelled: list[bool] = []

    async def slow(ctx: TurnContext) -> None:
        await ctx.acquire_slot(5)
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(ctx.stop_requested)  # not a Stop: the process is going down
            raise

    runner.start(request(user, uuid.uuid4(), Viewer(), quick))
    runner.start(request(user, uuid.uuid4(), Viewer(), slow))
    await until(lambda: runner.running_count == 2)
    await runner.shutdown(0.5)
    assert saved == ["quick saved"] and cancelled == [False]
    assert runner.running_count == 0
    with pytest.raises(RunnerClosingError):
        runner.start(request(user, uuid.uuid4(), Viewer(), quick))


# --- CHAT_RUNNER_CONCURRENCY -------------------------------------------------------


def test_chat_runner_concurrency_default_and_validation(monkeypatch):
    monkeypatch.delenv(constants.ENV_CHAT_RUNNER_CONCURRENCY, raising=False)
    assert constants._parse_chat_runner_concurrency() == 32
    monkeypatch.setenv(constants.ENV_CHAT_RUNNER_CONCURRENCY, "")
    assert constants._parse_chat_runner_concurrency() == 32  # empty means unset
    monkeypatch.setenv(constants.ENV_CHAT_RUNNER_CONCURRENCY, "12")
    assert constants._parse_chat_runner_concurrency() == 12
    for bad in ("0", "-3"):
        monkeypatch.setenv(constants.ENV_CHAT_RUNNER_CONCURRENCY, bad)
        with pytest.raises(ValueError, match="CHAT_RUNNER_CONCURRENCY"):
            constants._parse_chat_runner_concurrency()
    monkeypatch.setenv(constants.ENV_CHAT_RUNNER_CONCURRENCY, "many")
    with pytest.raises(ValueError, match="CHAT_RUNNER_CONCURRENCY"):
        constants._parse_chat_runner_concurrency()
    with pytest.raises(ValueError):
        InProcessTurnRunner(0)


# --- stop while finishing, user scoping, waiter order, tool-round preamble --------------


@pytest.mark.asyncio
async def test_a_stop_is_refused_once_the_turn_is_finishing_and_a_pending_one_is_withdrawn():
    runner = InProcessTurnRunner(4)
    user, conv = uuid.uuid4(), uuid.uuid4()
    finishing, release = asyncio.Event(), asyncio.Event()
    outcome: list[str] = []

    async def body(ctx: TurnContext) -> None:
        await ctx.acquire_slot(5)
        ctx.begin_finishing()
        finishing.set()
        await release.wait()
        outcome.append("stored")

    runner.start(request(user, conv, Viewer(), body))
    await finishing.wait()
    assert await runner.stop(TurnAddress(conv), requested_by=user) is False
    release.set()
    await idle(runner)
    assert outcome == ["stored"]

    # A Stop requested in the very loop turn the run returns in: withdrawn.
    done: list[str] = []

    async def racing(ctx: TurnContext) -> None:
        await ctx.acquire_slot(5)
        assert await runner.stop(TurnAddress(conv), requested_by=user) is True
        ctx.begin_finishing()
        await asyncio.sleep(0)  # the cancel would be delivered here
        done.append(f"stop_requested={ctx.stop_requested}")

    runner.start(request(user, conv, Viewer(), racing))
    await idle(runner)
    assert done == ["stop_requested=False"]


@pytest.mark.asyncio
async def test_operations_are_scoped_to_the_user():
    """Another user's prompt naming my conversation id never blocks my prompt,
    shows up in my turn's state, or fans out to my watchers."""
    runner = InProcessTurnRunner(4)
    me, intruder, conv = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    gate = asyncio.Event()
    intruder_viewer, my_viewer, my_watcher = Viewer(), Viewer(), Viewer()

    runner.start(request(intruder, conv, intruder_viewer, gated(gate)))
    # My own prompt for the same conversation is not "in progress".
    runner.start(request(me, conv, my_viewer, gated(gate, frames=[{"type": "text_chunk"}])))
    await runner.watch(me, conv, my_watcher)
    await until(lambda: runner.snapshot(me, conv).status == "running")
    await until(lambda: runner.snapshot(intruder, conv).status == "running")
    # Each sees only their own turn; frames of mine never reach the intruder's viewer.
    assert runner.snapshot(me, conv).turn_id == "turn-1"
    await until(
        lambda: (
            [f["type"] for f in my_watcher.frames if f["type"] == "text_chunk"] == ["text_chunk"]
        )
    )
    await asyncio.sleep(0.05)
    assert [f for f in intruder_viewer.frames if f["type"] == "text_chunk"] == []
    # The intruder cannot stop mine.
    assert await runner.stop(TurnAddress(conv), requested_by=uuid.uuid4()) is False
    gate.set()
    await idle(runner)


@pytest.mark.asyncio
async def test_a_user_limited_waiter_at_the_head_does_not_block_another_users_waiter():
    runner = InProcessTurnRunner(2)
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    conv_a1, conv_a2, conv_b, conv_c = (uuid.uuid4() for _ in range(4))
    gates = {k: asyncio.Event() for k in (conv_a1, conv_a2, conv_b, conv_c)}
    runner.start(request(a, conv_a1, Viewer(), gated(gates[conv_a1], limit=1)))
    await until(lambda: runner.snapshot(a, conv_a1).status == "running")
    runner.start(request(c, conv_c, Viewer(), gated(gates[conv_c], limit=1)))
    await until(lambda: runner.running_count == 2)
    # The queue, in order: A's second turn (A is at its limit), then B's first.
    runner.start(request(a, conv_a2, Viewer(), gated(gates[conv_a2], limit=1)))
    await until(lambda: runner.queued_count == 1)
    runner.start(request(b, conv_b, Viewer(), gated(gates[conv_b], limit=1)))
    await until(lambda: runner.queued_count == 2)
    # C ends: one slot frees. The head (A) cannot take it; B behind it must.
    gates[conv_c].set()
    await until(lambda: runner.snapshot(b, conv_b).status == "running")
    assert runner.snapshot(a, conv_a2).status == "queued"
    assert runner.snapshot(a, conv_a2).wait_reason == "user_limit"
    for g in gates.values():
        g.set()
    await idle(runner)


@pytest.mark.asyncio
async def test_the_streamer_reports_a_tool_round_so_its_preamble_is_never_the_answer():
    from pydantic_ai.messages import PartStartEvent, TextPart, ToolCallPart

    from backend.agents.llm import FinalTextStreamer
    from backend.agents.resume import TurnGathered, turn_gathered

    sent: list[str] = []
    rounds: list[int] = []

    async def cb(text: str) -> None:
        sent.append(text)

    async def events():
        yield PartStartEvent(index=0, part=TextPart(content="x" * 400))
        yield PartStartEvent(index=1, part=ToolCallPart(tool_name="t", args={}))

    token = turn_gathered.set(TurnGathered(tool_round_cb=lambda: rounds.append(1)))
    try:
        streamer = FinalTextStreamer(cb)
        await streamer(None, events())
    finally:
        turn_gathered.reset(token)
    assert sent  # the long preamble streamed (past the hold-back) ...
    assert rounds == [1]  # ... and the tool round was reported
    assert streamer.emitted is False


@pytest.mark.asyncio
async def test_shutdown_cancels_the_closing_activity_reads_of_ended_turns():
    """A turn that stored a prompt and set no outcome has its closing activity
    read from the database in a task of its own; none outlives the runner."""
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_read(*_args, **_kwargs):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    runner = InProcessTurnRunner(2)
    user, conv = uuid.uuid4(), uuid.uuid4()

    async def body(ctx: TurnContext) -> None:
        ctx.bind_conversation(conv)
        ctx.bind_prompt(uuid.uuid4(), uuid.uuid4(), "t")

    with patch("backend.services.conversation_activity.conversation_activity", slow_read):
        runner.start(request(user, conv, Viewer(), body))
        await asyncio.wait_for(started.wait(), 3)
        assert len(runner._background) == 1
        await runner.shutdown(0.1)
    assert cancelled.is_set()
    assert runner._background == set()


@pytest.mark.asyncio
async def test_a_stored_answer_is_not_the_running_text_and_the_chain_step_follows_frames():
    """Between a chained step's closing frame and the next step's `chain_step` frame (and
    while the finished turn's task is still ending) a reader of the snapshot must not be
    handed the finished answer as the running turn's text: it would draw it a second time.
    The snapshot also names the step in flight."""
    runner = InProcessTurnRunner(4)
    user, conv = uuid.uuid4(), uuid.uuid4()
    answered, next_step, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def body(ctx: TurnContext) -> None:
        ctx.bind_prompt(uuid.uuid4(), uuid.uuid4(), "turn-4")
        await ctx.acquire_slot(5)
        await ctx.send(
            {"type": "text_chunk", "turn_id": "turn-4", "content": "from A", "offset": 0}
        )
        await ctx.send({"type": "progress", "kind": "thinking"})
        await ctx.send({"type": "response", "turn_id": "turn-4", "content": "from A"})
        answered.set()
        await next_step.wait()
        await ctx.send({"type": "chain_step", "turn_id": "turn-5", "step": 1})
        await ctx.send(
            {"type": "text_chunk", "turn_id": "turn-5", "content": "from B", "offset": 0}
        )
        await release.wait()

    runner.start(request(user, conv, Viewer(), body))
    await answered.wait()
    snap = runner.snapshot(user, conv)
    assert (snap.status, snap.text, snap.progress, snap.chain_step) == ("running", "", None, 0)
    next_step.set()
    await until(lambda: runner.snapshot(user, conv).text == "from B")
    assert runner.snapshot(user, conv).chain_step == 1
    release.set()
    await idle(runner)


@pytest.mark.asyncio
async def test_a_step_noted_as_it_starts_is_what_the_snapshot_names():
    """A resumed paused step and a step another runner reclaimed start without a
    `chain_step` frame; they note their number as they begin, so the snapshot names it."""
    runner = InProcessTurnRunner(4)
    user, conv = uuid.uuid4(), uuid.uuid4()
    gate = asyncio.Event()

    async def body(ctx: TurnContext) -> None:
        ctx.bind_prompt(uuid.uuid4(), uuid.uuid4(), "turn-6")
        await ctx.acquire_slot(5)
        ctx.note_chain_step(3)
        await gate.wait()

    runner.start(request(user, conv, Viewer(), body))
    await until(lambda: runner.snapshot(user, conv).chain_step == 3)
    gate.set()
    await idle(runner)


# --- phone and desktop notifications -----------------------------------------------------------


def _ending(conv, outcome, *, persona: str | None = "Sales", pause: str | None = None):
    async def body(ctx: TurnContext) -> None:
        ctx.bind_conversation(conv)
        await ctx.acquire_slot(5)
        if persona is not None:
            await ctx.send({"type": "routed", "persona_id": "p", "persona_name": persona})
        if pause is not None:
            ctx.pause(pause)
        else:
            ctx.set_outcome(outcome)

    return body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "pause", "expected"),
    [
        (ConversationActivity.READY, None, "answer"),
        (ConversationActivity.FAILED, None, "failed"),
        (None, "tool_confirm", "waiting_approval"),
        (None, "user_choice", "waiting_question"),
        (None, "tool_limit", "waiting_continue"),
        (ConversationActivity.STOPPED, None, None),
    ],
)
async def test_a_turn_end_or_pause_asks_for_the_matching_notification(
    _no_database_for_the_closing_activity, outcome, pause, expected
):
    notified = _no_database_for_the_closing_activity
    runner = InProcessTurnRunner(2)
    user, conv = uuid.uuid4(), uuid.uuid4()
    runner.start(request(user, conv, Viewer(), _ending(conv, outcome, pause=pause)))
    await idle(runner)
    await until(lambda: expected is None or bool(notified))
    assert notified == ([] if expected is None else [(user, conv, expected, "Sales")])


@pytest.mark.asyncio
async def test_a_turn_with_no_persona_name_still_asks_and_a_busy_dot_never_does(
    _no_database_for_the_closing_activity,
):
    notified = _no_database_for_the_closing_activity
    runner = InProcessTurnRunner(2)
    user, conv = uuid.uuid4(), uuid.uuid4()
    runner.start(
        request(user, conv, Viewer(), _ending(conv, ConversationActivity.READY, persona=None))
    )
    await idle(runner)
    await until(lambda: bool(notified))
    assert notified == [(user, conv, "answer", None)]
