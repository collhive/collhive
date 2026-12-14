# ruff: noqa: F811 - the shared fixtures are imported from test_detached_turns by name
"""The chat runner queue and runner workers.

Two independent runner "processes" in one test process (the bus shape): each
has its OWN ``PostgresBus`` (its own LISTEN connection), its OWN
``InProcessTurnRunner`` and its OWN ``ChatRunner``, over one database. The real
``_process_turn`` runs wherever a test needs a real turn (the intake half stores
and queues the prompt, the runner half claims and runs it); raw queued rows where
only the claim matters.

Covered: every attempt claimed exactly once, oldest first, by racing runners; the
per-user limit across runners under a race; a user at their limit never blocking
another user; a missed NOTIFY picked up by the poll (and NOTIFY waking a runner
before it); a dead runner's turn put back from its checkpoint and continued by
another runner without resending the call in flight, at most twice, then failed
with Continue and Retry; one put-back per death when several processes notice; a
graceful drain handing turns back uncounted; runner presence and its reaping;
``wait_reason``; no runner -> stays queued; attachments through a runner.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import func, select, update

from backend.agents.supervisor import SupervisorResult
from backend.api.chat import run_claimed_turn
from backend.constants import CALL_LOST_RESULT
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import Conversation, Message
from backend.db.models.platform import ChatRunnerRow
from backend.services import chat_runners as presence
from backend.services._conversations_crypto import encrypt_message_content
from backend.services.turn_heartbeat import hand_back_attempt
from backend.services.turn_queue import (
    claim_next_turn,
    queued_wait_reason,
    requeue_dead_turns,
)
from backend.tests.fixtures.chat_queue import intake
from backend.tests.fixtures.persona_access import conversation_selecting
from backend.tests.fixtures.waits import DEFAULT_WAIT_SECONDS, idle, until_async
from backend.tests.integration.test_bus_two_processes import (  # noqa: F401 - fixture
    Node,
    nodes,
    settled,
)
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    PROMPT,
    Viewer,
    _patched_supervisor,
    _truncate_after,
    prompt_row,
    session_factory,
    until,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _fetch_messages,
    _get_conversation_detail,
    _make_conversation,
    _make_user,
)
from backend.tests.integration.test_paused_turns import Dispatches, Loop
from backend.tests.integration.test_repeat_call_guard import _READ, _world
from backend.turns.chat_runner import ChatRunner

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


# --- helpers -----------------------------------------------------------------------------


async def queued_row(
    maker, user_id, conv_id, *, age_seconds: float = 0.0, status: str = "queued", request=True
) -> Message:
    """A prompt row as the queue holds it (no content a runner would read: these
    tests only claim)."""
    async with maker() as s:
        row = Message(
            conversation_id=conv_id,
            sequence=1,
            role="user",
            content=await encrypt_message_content(s, "hello", user_id),
            turn_status=status,
            heartbeat_at=func.clock_timestamp(),
            heartbeat_claim=uuid.uuid4(),
            heartbeat_ended=False,
            turn_request={"kind": "prompt"} if request else None,
            turn_queued_at=func.clock_timestamp() - timedelta(seconds=age_seconds),
        )
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row


async def row_of(maker, message_id) -> Message:
    async with maker() as s:
        return (await s.execute(select(Message).where(Message.id == message_id))).scalar_one()


async def running_for(maker, user_id) -> int:
    async with maker() as s:
        return (
            await s.execute(
                select(func.count())
                .select_from(Message)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(Conversation.user_id == user_id, Message.turn_status == "running")
            )
        ).scalar_one()


def chat_runner_of(node: Node, **kwargs) -> ChatRunner:
    return ChatRunner(node.runner, run_claimed_turn, bus=node.bus, **kwargs)


async def world(maker, calls_tools: bool = True):
    async with maker() as s:
        w, persona = await _world(s, {"get_balance": _READ})
        conv = await conversation_selecting(s, w.user.id, persona.id)
        await s.commit()
        return w.user, conv


# --- the claim ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_runners_claim_every_queued_turn_exactly_once_and_oldest_first(session_factory):
    users = [await _make_user(session_factory) for _ in range(8)]
    rows = []
    for i, user in enumerate(users):
        conv = await _make_conversation(session_factory, user.id)
        # Queue order is NOT creation order: older age first.
        rows.append(await queued_row(session_factory, user.id, conv.id, age_seconds=100 - i * 10))
    runner_a, runner_b = uuid.uuid4(), uuid.uuid4()
    claimed: dict[uuid.UUID, list[uuid.UUID]] = {runner_a: [], runner_b: []}
    timeline: list[uuid.UUID] = []  # every claim, in the order the claims came back

    async def drain(runner_id):
        while True:
            got = await claim_next_turn(runner_id, 5)
            if got is None:
                return
            claimed[runner_id].append(got.message_id)
            timeline.append(got.message_id)

    await asyncio.gather(drain(runner_a), drain(runner_b))
    everything = claimed[runner_a] + claimed[runner_b]
    assert sorted(everything) == sorted(r.id for r in rows)  # all of them
    assert len(set(everything)) == len(everything)  # each exactly once
    # Oldest first within each runner (the queue order is the age order).
    order = [r.id for r in rows]
    for ids in claimed.values():
        assert ids == sorted(ids, key=order.index)
    # And the queue is taken oldest first overall: the k-th claim to come back is
    # among the oldest k + 2 (two claims in flight can come back swapped). Not
    # "each runner's first claim is among the three oldest": on a loaded machine
    # one runner can finish several claims before the other has started.
    for position, message_id in enumerate(timeline):
        assert order.index(message_id) <= position + 2, (position, order.index(message_id))


@pytest.mark.asyncio
async def test_a_claimed_turn_is_running_under_its_runner_with_a_fresh_beat(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    row = await queued_row(session_factory, user.id, conv.id)
    runner_id = uuid.uuid4()
    got = await claim_next_turn(runner_id, 5)
    assert got is not None and got.message_id == row.id and got.claim == row.heartbeat_claim
    after = await row_of(session_factory, row.id)
    assert after.turn_status == "running" and after.turn_runner_id == runner_id
    assert await claim_next_turn(uuid.uuid4(), 5) is None  # nothing left to take


@pytest.mark.asyncio
async def test_an_attempt_with_no_stored_request_is_not_claimable(session_factory):
    """Still being stored (its intake has not queued it yet)."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await queued_row(session_factory, user.id, conv.id, request=False)
    assert await claim_next_turn(uuid.uuid4(), 5) is None


@pytest.mark.asyncio
async def test_the_per_user_limit_holds_across_runners_under_a_race(session_factory):
    """Four runners claim for one user whose limit is 3, at once, round after
    round: the database count - made atomic by a per-user lock - never lets the
    running turns exceed the limit."""
    user = await _make_user(session_factory)
    for _round in range(6):
        for _ in range(8):
            conv = await _make_conversation(session_factory, user.id)
            await queued_row(session_factory, user.id, conv.id)

        async def claimer():
            return [await claim_next_turn(uuid.uuid4(), 3) for _ in range(4)]

        results = await asyncio.gather(*(claimer() for _ in range(4)))
        taken = [c for per_runner in results for c in per_runner if c is not None]
        running = await running_for(session_factory, user.id)
        assert len(taken) == running <= 3, (_round, len(taken), running)
        assert running == 3
        async with session_factory() as s:  # next round starts clean
            await s.execute(update(Message).values(turn_status="ended", heartbeat_ended=True))
            await s.commit()


@pytest.mark.asyncio
async def test_two_runners_with_different_candidate_lists_cannot_both_take_the_last_slot(
    session_factory,
):
    """The limit is the DATABASE's count made atomic per user, not a property of
    one runner's candidate list: two runners that computed their lists at
    different moments (a turn ended in between) can hold different queued turns of
    one user, and must not both claim into the one slot left - round after round."""
    from backend.services.turn_queue import _try_claim

    user = await _make_user(session_factory)
    for _round in range(10):
        async with session_factory() as s:  # next round starts clean
            await s.execute(update(Message).values(turn_status="ended", heartbeat_ended=True))
            await s.commit()
        for _ in range(2):  # two running: one slot left of three
            conv = await _make_conversation(session_factory, user.id)
            await queued_row(session_factory, user.id, conv.id, status="running")
        waiting = []
        for _ in range(2):
            conv = await _make_conversation(session_factory, user.id)
            waiting.append(await queued_row(session_factory, user.id, conv.id))
        got = await asyncio.gather(
            _try_claim(uuid.uuid4(), waiting[0].id, user.id, 3),
            _try_claim(uuid.uuid4(), waiting[1].id, user.id, 3),
        )
        assert sum(c is not None for c in got) == 1, _round
        assert await running_for(session_factory, user.id) == 3


@pytest.mark.asyncio
async def test_a_user_at_their_limit_never_blocks_another_users_queued_turn(session_factory):
    busy = await _make_user(session_factory)
    other = await _make_user(session_factory)
    running_conv = await _make_conversation(session_factory, busy.id)
    await queued_row(session_factory, busy.id, running_conv.id, status="running")
    # `busy` has older queued turns waiting behind their limit; `other` has a newer one.
    for age in (500, 400, 300):
        conv = await _make_conversation(session_factory, busy.id)
        await queued_row(session_factory, busy.id, conv.id, age_seconds=age)
    other_conv = await _make_conversation(session_factory, other.id)
    other_row = await queued_row(session_factory, other.id, other_conv.id, age_seconds=1)
    got = await claim_next_turn(uuid.uuid4(), 1)
    assert got is not None and got.message_id == other_row.id and got.user_id == other.id
    assert await claim_next_turn(uuid.uuid4(), 1) is None  # busy stays queued


@pytest.mark.asyncio
async def test_one_users_long_queue_does_not_hide_another_users_turn_behind_the_window(
    session_factory,
):
    busy = await _make_user(session_factory)
    other = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, busy.id)
    await queued_row(session_factory, busy.id, conv.id, status="running")
    with patch("backend.services.turn_queue.CHAT_RUNNER_CLAIM_WINDOW", 2):
        for age in (900, 800, 700, 600):
            c = await _make_conversation(session_factory, busy.id)
            await queued_row(session_factory, busy.id, c.id, age_seconds=age)
        oc = await _make_conversation(session_factory, other.id)
        row = await queued_row(session_factory, other.id, oc.id, age_seconds=1)
        got = await claim_next_turn(uuid.uuid4(), 1)
    assert got is not None and got.message_id == row.id


# --- wake-ups ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_missed_notify_is_picked_up_by_the_poll(nodes, session_factory):
    a, _b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    row = await queued_row(session_factory, user.id, conv.id)
    ran: list[uuid.UUID] = []

    async def fake_turn(claimed, ctx):
        ran.append(claimed.message_id)

    runner = ChatRunner(a.runner, fake_turn, bus=a.bus, poll_seconds=0.2)
    await runner.start()
    try:
        # No NOTIFY was ever sent for this row: only the poll can find it.
        await until(lambda: ran == [row.id])
    finally:
        await runner.stop(0.2)


@pytest.mark.asyncio
async def test_a_notify_wakes_a_runner_long_before_its_poll(nodes, session_factory):
    a, _b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    ran: list[uuid.UUID] = []

    async def fake_turn(claimed, ctx):
        ran.append(claimed.message_id)

    runner = ChatRunner(a.runner, fake_turn, bus=a.bus, poll_seconds=60.0)
    await runner.start()
    try:
        await asyncio.sleep(0.3)  # the first pass found nothing; the next poll is 60 s away
        row = await queued_row(session_factory, user.id, conv.id)
        await wake_runners_on(a.bus)
        await until(lambda: ran == [row.id], timeout=5.0)
    finally:
        await runner.stop(0.2)


async def wake_runners_on(bus) -> None:
    from backend.bus import queue_channel

    await bus.publish(queue_channel(), b"1")


# --- real turns through the queue ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_prompt_is_queued_by_the_intake_and_run_by_a_runner(nodes, session_factory):
    a, b = nodes  # the intake is on B (a web process); the runner is A's
    user, conv = await world(session_factory)
    origin = Viewer()

    async def supervisor(**kwargs):
        return SupervisorResult(response="the answer", persona_name="p")

    with _patched_supervisor(supervisor):
        await intake(
            b.runner,
            session_factory,
            user,
            origin,
            {"message": PROMPT, "conversation_id": str(conv.id)},
        )
        queued = await prompt_row(session_factory, conv.id)
        # Nothing ran: the prompt waits, with its request stored.
        assert queued.turn_status == "queued" and queued.turn_request["kind"] == "prompt"
        assert await queued_wait_reason(user.id) == "no_runner"
        assert [f["wait_reason"] for f in origin.of_type("turn_state")] == ["no_runner"]
        # A runner (A's) takes it; its frames reach the sender on B over the bus.
        assert await chat_runner_of(a).claim_available() == 1
        await until(lambda: origin.of_type("response") != [])
        await settled(a.runner)
    assert origin.of_type("response")[0]["content"] == "the answer"
    assert (await prompt_row(session_factory, conv.id)).turn_status == "ended"
    states = [f["status"] for f in origin.of_type("turn_state")]
    assert states[0] == "queued" and "running" in states and states[-1] == "idle"


@pytest.mark.asyncio
async def test_no_runner_alive_keeps_the_turn_queued_with_no_runner_as_the_reason(
    nodes, session_factory
):
    _a, b = nodes
    user, conv = await world(session_factory)
    origin = Viewer()
    await intake(
        b.runner,
        session_factory,
        user,
        origin,
        {"message": PROMPT, "conversation_id": str(conv.id)},
    )
    assert await presence.alive_runner_count() == 0
    assert await queued_wait_reason(user.id) == "no_runner"
    detail = await _get_conversation_detail(user, conv.id)
    assert detail.active_turn.status == "queued" and detail.active_turn.wait_reason == "no_runner"
    from backend.services.health import check_chat_runner

    assert await check_chat_runner(timeout_s=DEFAULT_WAIT_SECONDS) is False
    # It stays queued: no fallback ran it, and it was not refused.
    row = await prompt_row(session_factory, conv.id)
    assert row.turn_status == "queued" and origin.of_type("error") == []
    # A runner comes up: the wait reason changes and the turn can start.
    runner_id = uuid.uuid4()
    await presence.register_runner(runner_id, "runner-1", 4)
    assert await queued_wait_reason(user.id) == "capacity"
    assert await check_chat_runner(timeout_s=DEFAULT_WAIT_SECONDS) is True


@pytest.mark.asyncio
async def test_a_queued_turn_behind_the_user_limit_says_user_limit(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await queued_row(session_factory, user.id, conv.id, status="running")
    await presence.register_runner(uuid.uuid4(), "runner-1", 4)
    with patch("backend.services.chat_turn.get_user_running_turns_limit", return_value=1):
        assert await queued_wait_reason(user.id) == "user_limit"
    with patch("backend.services.chat_turn.get_user_running_turns_limit", return_value=2):
        assert await queued_wait_reason(user.id) == "capacity"


@pytest.mark.asyncio
async def test_a_stalled_queue_makes_health_not_ok_even_with_a_runner(session_factory):
    from backend.services.health import check_chat_runner

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await presence.register_runner(uuid.uuid4(), "runner-1", 4)
    await queued_row(session_factory, user.id, conv.id, age_seconds=120)  # past the 60 s default
    assert await check_chat_runner(timeout_s=DEFAULT_WAIT_SECONDS) is False
    overview = await presence.runner_overview()
    assert overview.alive_count == 1 and overview.stalled and overview.queued_turns == 1
    assert overview.oldest_wait_seconds >= 120
    with patch("backend.services.chat_runners.CHAT_QUEUE_STALL_SECONDS", 600.0):
        assert (
            await check_chat_runner(timeout_s=DEFAULT_WAIT_SECONDS) is True
        )  # waiting, but not for long


# --- a runner dies ------------------------------------------------------------------------


class GatedDispatches(Dispatches):
    """Records every dispatch; call ``block_on`` waits for ``gate`` (the runner
    dies while it is in flight)."""

    def __init__(self, block_on: int | None = None) -> None:
        super().__init__()
        self.block_on = block_on
        self.reached = asyncio.Event()
        self.gate = asyncio.Event()

    async def call_tool(self, base_url, server_name, tool_name, arguments, **kwargs):
        self.args.append(arguments["n"])
        if arguments["n"] == self.block_on:
            self.reached.set()
            await self.gate.wait()
        return {"tool": tool_name, "n": arguments["n"]}


async def _noop(*_a, **_kw):
    return False


def patched_world(loop: Loop, dispatches: Dispatches):
    async def _resolve(model_id, _db):
        return loop.model()

    return (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=dispatches.call_tool),
    )


async def kill(node: Node) -> None:
    """The runner process dies: it writes no end, no hand-back, beats no more."""
    with (
        patch("backend.services.turn_heartbeat._write_end", _noop),
        patch("backend.services.turn_heartbeat._write_hand_back", _noop),
        patch("backend.services.turn_heartbeat.touch_turn_heartbeat", _noop),
    ):
        await node.runner.shutdown(0.05)
    node.runner._closing = False  # (a fresh process would be a fresh runner)


async def age_the_beat(maker, conv_id, seconds: int = 3600) -> None:
    """Long enough ago that the turn's runner is past the dead-after bound."""
    async with maker() as s:
        await s.execute(
            update(Message)
            .where(Message.conversation_id == conv_id, Message.role == "user")
            .values(heartbeat_at=Message.heartbeat_at - timedelta(seconds=seconds))
        )
        await s.commit()


@pytest.mark.asyncio
async def test_a_dead_runners_turn_is_continued_by_another_runner_without_resending(
    nodes, session_factory
):
    a, b = nodes
    user, conv = await world(session_factory)
    origin = Viewer()
    loop, dispatches = Loop(calls=3), GatedDispatches(block_on=1)
    p1, p2 = patched_world(loop, dispatches)
    with p1, p2:
        await intake(
            a.runner,
            session_factory,
            user,
            Viewer(),
            {"message": PROMPT, "conversation_id": str(conv.id)},
        )
        # The tab is on process B (A, which took the prompt, is about to die).
        await b.runner.watch(user.id, conv.id, origin)
        assert await chat_runner_of(a).claim_available() == 1
        await asyncio.wait_for(dispatches.reached.wait(), 10)  # call 1 is in flight
        await kill(a)  # A dies with that call in flight
        await age_the_beat(session_factory, conv.id)
        dispatches.block_on = None

        runner_b = chat_runner_of(b)
        await runner_b.sweep_dead_turns()
        queued = await prompt_row(session_factory, conv.id)
        assert queued.turn_status == "queued" and queued.turn_requeues == 1
        assert queued.turn_request["continued"] is True and queued.turn_checkpoint is not None
        assert await runner_b.claim_available() == 1
        await until(lambda: origin.of_type("response") != [])
        await idle(b.runner)
    # Call 1 was in flight when A died: it is NOT sent again, and the model was
    # told its outcome is unknown. Calls 0 and 2 ran once each.
    assert dispatches.args == [0, 1, 2]
    assert any("server restarted during this call" in t for t in loop.tool_return_texts)
    assert CALL_LOST_RESULT.split(";")[0][:20] in " ".join(loop.tool_return_texts)
    assert origin.of_type("response")[0]["content"] == "All done."
    done = await prompt_row(session_factory, conv.id)
    assert done.turn_status == "ended" and done.turn_requeues == 1


@pytest.mark.asyncio
async def test_a_turn_that_keeps_killing_its_runner_is_continued_twice_then_failed(
    nodes, session_factory
):
    a, b = nodes
    user, conv = await world(session_factory)
    origin = Viewer()
    loop, dispatches = Loop(calls=100), GatedDispatches(block_on=0)
    p1, p2 = patched_world(loop, dispatches)
    with p1, p2:
        await intake(
            a.runner,
            session_factory,
            user,
            origin,
            {"message": PROMPT, "conversation_id": str(conv.id)},
        )
        for death in range(3):
            node = (a, b)[death % 2]
            runner = chat_runner_of(node)
            dispatches.reached.clear()
            dispatches.block_on = death  # (the model asks for call n at its n-th request)
            assert await runner.claim_available() == 1
            await asyncio.wait_for(dispatches.reached.wait(), 10)
            await kill(node)
            await age_the_beat(session_factory, conv.id)
            outcome = await requeue_dead_turns()
            if death < 2:
                assert len(outcome.requeued) == 1 and outcome.failed == []
                assert (await prompt_row(session_factory, conv.id)).turn_requeues == death + 1
            else:
                assert outcome.requeued == [] and len(outcome.failed) == 1
    row = await prompt_row(session_factory, conv.id)
    assert row.turn_status == "ended" and row.turn_requeues == 2
    # Failed, with Continue and Retry offered (the checkpoint is kept).
    detail = await _get_conversation_detail(user, conv.id)
    assert detail.active_turn is None
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry.allowed is True and retry.can_continue is True
    # ... and a Retry/Continue is a fresh attempt: the counter starts again.
    assert row.turn_checkpoint is not None


@pytest.mark.asyncio
async def test_several_processes_noticing_one_death_put_it_back_once(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    row = await queued_row(session_factory, user.id, conv.id, status="running")
    await age_the_beat(session_factory, conv.id)
    outcomes = await asyncio.gather(*(requeue_dead_turns() for _ in range(8)))
    assert sum(len(o.requeued) for o in outcomes) == 1
    assert sum(len(o.failed) for o in outcomes) == 0
    after = await row_of(session_factory, row.id)
    assert after.turn_status == "queued" and after.turn_requeues == 1
    assert after.heartbeat_claim != row.heartbeat_claim  # a new claim: stragglers are ignored


@pytest.mark.asyncio
async def test_a_dead_turn_without_a_checkpoint_is_requeued_as_a_fresh_start(
    nodes, session_factory
):
    a, _b = nodes
    user, conv = await world(session_factory)
    origin = Viewer()

    async def supervisor(**kwargs):
        return SupervisorResult(response="fresh", persona_name="p")

    with _patched_supervisor(supervisor):
        await intake(
            a.runner,
            session_factory,
            user,
            origin,
            {"message": PROMPT, "conversation_id": str(conv.id)},
        )
        # The runner claimed it and died before its first call: running, no checkpoint.
        got = await claim_next_turn(uuid.uuid4(), 5)
        assert got is not None
        await age_the_beat(session_factory, conv.id)
        outcome = await requeue_dead_turns()
        assert len(outcome.requeued) == 1
        row = await prompt_row(session_factory, conv.id)
        assert row.turn_checkpoint is None and row.turn_requeues == 1
        assert await chat_runner_of(a).claim_available() == 1
        await until(lambda: origin.of_type("response") != [])
        await settled(a.runner)
    assert origin.of_type("response")[0]["content"] == "fresh"


@pytest.mark.asyncio
async def test_a_read_a_new_prompt_and_a_runner_poll_all_notice_a_death(nodes, session_factory):
    a, _b = nodes
    user = await _make_user(session_factory)
    # Read:
    conv1 = await _make_conversation(session_factory, user.id)
    row1 = await queued_row(session_factory, user.id, conv1.id, status="running")
    await age_the_beat(session_factory, conv1.id)
    detail = await _get_conversation_detail(user, conv1.id)
    assert detail.active_turn is not None and detail.active_turn.status == "queued"
    assert (await row_of(session_factory, row1.id)).turn_requeues == 1
    # A new prompt: the dead turn is put back and the new prompt waits behind it.
    conv2 = await _make_conversation(session_factory, user.id)
    row2 = await queued_row(session_factory, user.id, conv2.id, status="running")
    await age_the_beat(session_factory, conv2.id)
    from backend.services._conversations_persistence import (
        ConversationTurnInProgressError,
        persist_user_message,
    )

    async with session_factory() as db:
        conversation = await db.get(
            __import__("backend.db.models.conversations", fromlist=["Conversation"]).Conversation,
            conv2.id,
        )
        with pytest.raises(ConversationTurnInProgressError):
            await persist_user_message(db, conversation, "again", with_heartbeat=True)
    assert (await row_of(session_factory, row2.id)).turn_requeues == 1
    # A runner's poll:
    conv3 = await _make_conversation(session_factory, user.id)
    row3 = await queued_row(session_factory, user.id, conv3.id, status="running")
    await age_the_beat(session_factory, conv3.id)
    await chat_runner_of(a).sweep_dead_turns()
    assert (await row_of(session_factory, row3.id)).turn_requeues == 1


# --- shutdown ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_graceful_drain_hands_the_turn_back_uncounted_and_another_runner_finishes_it(
    nodes, session_factory
):
    a, b = nodes
    user, conv = await world(session_factory)
    origin = Viewer()
    loop, dispatches = Loop(calls=3), GatedDispatches(block_on=1)
    p1, p2 = patched_world(loop, dispatches)
    with p1, p2:
        await intake(
            a.runner,
            session_factory,
            user,
            Viewer(),
            {"message": PROMPT, "conversation_id": str(conv.id)},
        )
        await b.runner.watch(user.id, conv.id, origin)
        await b.runner.watch(user.id, conv.id, origin)
        runner_a = chat_runner_of(a, poll_seconds=30.0)
        await runner_a.start()
        await wake_runners_on(a.bus)
        await asyncio.wait_for(dispatches.reached.wait(), 10)
        await runner_a.stop(0.1)  # shutdown: stop claiming, drain briefly, hand back
        handed = await prompt_row(session_factory, conv.id)
        assert handed.turn_status == "queued"
        assert handed.turn_requeues == 0  # a graceful hand-off is not counted
        assert handed.turn_request["continued"] is True
        assert handed.turn_checkpoint is not None
        assert await presence_rows(session_factory) == []  # its presence row is gone
        dispatches.block_on = None
        assert await chat_runner_of(b).claim_available() == 1
        await until(lambda: origin.of_type("response") != [])
        await idle(b.runner)
    assert dispatches.args == [0, 1, 2]
    assert (await prompt_row(session_factory, conv.id)).turn_requeues == 0


async def presence_rows(maker) -> list[ChatRunnerRow]:
    async with maker() as s:
        return list((await s.execute(select(ChatRunnerRow))).scalars().all())


# --- presence ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_runner_registers_beats_and_removes_its_presence_row(nodes, session_factory):
    a, _b = nodes

    async def fake_turn(claimed, ctx):
        await asyncio.sleep(0)

    runner = ChatRunner(a.runner, fake_turn, bus=a.bus, heartbeat_seconds=0.1, poll_seconds=30.0)
    await runner.start()
    try:
        [row] = await presence_rows(session_factory)
        assert row.id == runner.runner_id and row.cap == a.runner.capacity
        assert ":" in row.label  # host:pid
        first_beat = row.heartbeat_at
        await until_async(lambda: beat_after(session_factory, first_beat))
        assert await presence.alive_runner_count() == 1
    finally:
        await runner.stop(0.1)
    assert await presence_rows(session_factory) == []
    assert await presence.alive_runner_count() == 0


async def beat_after(maker, then) -> bool:
    rows = await presence_rows(maker)
    return bool(rows) and rows[0].heartbeat_at > then


@pytest.mark.asyncio
async def test_a_runner_that_stopped_beating_is_not_alive_and_is_reaped(session_factory):
    alive, stale, ancient = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for runner_id in (alive, stale, ancient):
        await presence.register_runner(runner_id, f"runner-{runner_id.hex[:4]}", 4)
    async with session_factory() as s:
        await s.execute(
            update(ChatRunnerRow)
            .where(ChatRunnerRow.id == stale)
            .values(heartbeat_at=func.clock_timestamp() - timedelta(seconds=120))
        )
        await s.execute(
            update(ChatRunnerRow)
            .where(ChatRunnerRow.id == ancient)
            .values(heartbeat_at=func.clock_timestamp() - timedelta(hours=2))
        )
        await s.commit()
    assert await presence.alive_runner_count() == 1
    overview = await presence.runner_overview()
    assert {r.id: r.alive for r in overview.runners} == {alive: True, stale: False, ancient: False}
    assert overview.capacity == 4  # only the live runner counts
    assert await presence.reap_stale_runners() == 1  # only the ancient one (10 min)
    assert {r.id for r in await presence_rows(session_factory)} == {alive, stale}


@pytest.mark.asyncio
async def test_slots_in_use_follow_the_runner(nodes, session_factory):
    a, _b = nodes
    user, conv = await world(session_factory)
    origin = Viewer()
    loop, dispatches = Loop(calls=1), GatedDispatches(block_on=0)
    p1, p2 = patched_world(loop, dispatches)
    with p1, p2:
        await intake(
            a.runner,
            session_factory,
            user,
            origin,
            {"message": PROMPT, "conversation_id": str(conv.id)},
        )
        runner = chat_runner_of(a, heartbeat_seconds=0.1, poll_seconds=30.0)
        await runner.start()
        try:
            await wake_runners_on(a.bus)
            await asyncio.wait_for(dispatches.reached.wait(), 10)
            await until_async(lambda: slots_are(session_factory, 1))
            dispatches.gate.set()
            await until_async(lambda: slots_are(session_factory, 0))
        finally:
            await runner.stop(0.5)


async def slots_are(maker, n: int) -> bool:
    rows = await presence_rows(maker)
    return bool(rows) and rows[0].slots_in_use == n


# --- attachments through a runner ---------------------------------------------------------

PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f"
    b"\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\xcf\xc0\xf0\x1f\x00\x05\x00\x01\xff\x89\x99=\x1d"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


async def _upload(user, conv, *, data: bytes = PNG, media_type: str = "image/png"):
    from backend.services.attachment_uploads import store_pending_upload

    return await store_pending_upload(
        user_id=user.id,
        conversation_id=conv.id,
        media_type=media_type,
        filename="dot.png",
        data=data,
    )


@pytest.mark.asyncio
async def test_a_runner_reads_the_prompts_files_from_the_blob_store(nodes, session_factory):
    from backend.db.constants import Modality

    a, b = nodes
    user, conv = await world(session_factory)
    upload = await _upload(user, conv)
    origin = Viewer()
    seen: dict = {}

    async def supervisor(**kwargs):
        seen["attachments"] = kwargs.get("attachments")
        seen["refs"] = kwargs.get("attachment_refs")
        return SupervisorResult(response="I see a dot", persona_name="p")

    frame = {
        "message": "look",
        "conversation_id": str(conv.id),
        "attachment_ids": [str(upload.attachment_id)],
    }
    allow_images = patch(
        "backend.api.chat.get_answering_modalities",
        return_value={Modality.IMAGE},
    )
    with _patched_supervisor(supervisor), allow_images:
        # The intake (a web process) validates and binds the file, reads none of it.
        await intake(b.runner, session_factory, user, origin, frame)
        assert seen == {}  # nothing ran on the receiving process
        queued = await prompt_row(session_factory, conv.id)
        assert queued.turn_status == "queued"
        # A runner (the other process) reads the stored file back, like a Retry.
        assert await chat_runner_of(a).claim_available() == 1
        await until(lambda: origin.of_type("response") != [])
        await settled(a.runner)
    [binary] = seen["attachments"]
    assert binary.data == PNG and binary.media_type == "image/png"
    [ref] = seen["refs"]
    assert (ref.filename, ref.media_type, ref.byte_size) == ("dot.png", "image/png", len(PNG))
    assert ref.attachment_id is not None and ref.data == PNG
    assert origin.of_type("response")[0]["content"] == "I see a dot"


@pytest.mark.asyncio
async def test_a_runner_reruns_the_capability_gate_on_the_stored_files(nodes, session_factory):
    from backend.db.constants import Modality

    a, b = nodes
    user, conv = await world(session_factory)
    upload = await _upload(user, conv)
    origin = Viewer()
    ran: list = []

    async def supervisor(**kwargs):
        ran.append(1)
        return SupervisorResult(response="no", persona_name="p")

    frame = {
        "message": "look",
        "conversation_id": str(conv.id),
        "attachment_ids": [str(upload.attachment_id)],
    }
    with _patched_supervisor(supervisor):
        with patch(
            "backend.api.chat.get_answering_modalities",
            return_value={Modality.IMAGE},
        ):
            await intake(b.runner, session_factory, user, origin, frame)
        # By the time a runner takes it, the persona's model no longer reads images.
        with patch("backend.api.chat.get_answering_modalities", return_value=set()):
            assert await chat_runner_of(a).claim_available() == 1
            await until(lambda: origin.of_type("error") != [])
            await settled(a.runner)
    assert origin.of_type("error")[0]["code"] == "model_no_image_support"
    assert ran == []  # the model was never called
    assert (await prompt_row(session_factory, conv.id)).turn_status == "ended"


@pytest.mark.asyncio
async def test_a_bad_file_is_refused_at_once_by_the_intake_and_nothing_is_queued(
    nodes, session_factory
):

    _a, b = nodes
    user, conv = await world(session_factory)
    upload = await _upload(user, conv)
    origin = Viewer()
    frame = {
        "message": "look",
        "conversation_id": str(conv.id),
        "attachment_ids": [str(upload.attachment_id)],
    }
    with patch("backend.api.chat.get_answering_modalities", return_value=set()):
        await intake(b.runner, session_factory, user, origin, frame)
    assert origin.of_type("error")[0]["code"] == "model_no_image_support"
    assert await _fetch_messages(session_factory, conv.id) == []  # no prompt, no queue entry


@pytest.mark.asyncio
async def test_a_failed_start_hands_the_attempt_back_once_and_the_pass_stops(session_factory):
    """A claimed attempt that cannot start (its conversation still has a run in
    flight) is handed back and the pass ENDS: it does not claim again at once,
    racing the hand-back's own commit. The slot listener and the
    poll bring the runner back for it."""
    from backend.turns import InProcessTurnRunner, TurnInProgressError
    from backend.turns.chat_runner import ChatRunner

    for _ in range(2):
        user = await _make_user(session_factory)
        conv = await _make_conversation(session_factory, user.id)
        await queued_row(session_factory, user.id, conv.id)
    turns = InProcessTurnRunner()
    runner = ChatRunner(turns, run_claimed_turn)
    claims, hand_backs = [], []
    real_claim = claim_next_turn

    async def counting_claim(*a, **kw):
        got = await real_claim(*a, **kw)
        claims.append(got)
        return got

    async def counting_hand_back(*a, **kw):
        hand_backs.append(a)

    def refuse(request):
        raise TurnInProgressError("busy")

    with (
        patch("backend.turns.chat_runner.claim_next_turn", counting_claim),
        patch("backend.turns.chat_runner.hand_back_attempt", counting_hand_back),
        patch.object(turns, "start", refuse),
    ):
        assert await runner.claim_available() == 0
        await asyncio.sleep(0)  # the fire-and-forget hand-back task
    assert len(claims) == 1
    assert len(hand_backs) == 1


@pytest.mark.asyncio
async def test_a_blocked_attempt_and_the_turns_behind_it_start_as_soon_as_its_conversation_is_free(
    session_factory,
):
    """The oldest queued attempt's conversation still has a turn in flight, so its
    claim is handed back and the pass ends. When that turn ends the runner is woken
    (no slot was freed, a conversation was): the blocked attempt and another user's
    ready turn then start at once, not after the poll."""
    from backend.turns import InProcessTurnRunner, TurnRequest

    blocked_user = await _make_user(session_factory)
    blocked_conv = await _make_conversation(session_factory, blocked_user.id)
    other_user = await _make_user(session_factory)
    other_conv = await _make_conversation(session_factory, other_user.id)
    first = await queued_row(session_factory, blocked_user.id, blocked_conv.id, age_seconds=20)
    second = await queued_row(session_factory, other_user.id, other_conv.id, age_seconds=10)

    turns = InProcessTurnRunner()
    release = asyncio.Event()

    class _Origin:
        async def send(self, frame):
            return None

    async def in_flight(turn):
        await release.wait()

    started: dict[uuid.UUID, float] = {}

    async def run_turn(claimed, ctx):
        started[claimed.message_id] = asyncio.get_running_loop().time()

    runner = ChatRunner(turns, run_turn, poll_seconds=30)  # the poll cannot be what wakes it
    turns.slot_listeners.append(runner._wake.set)
    hand_backs = []
    real_hand_back = hand_back_attempt

    async def counting_hand_back(*a, **kw):
        hand_backs.append(a)
        return await real_hand_back(*a, **kw)

    with patch("backend.turns.chat_runner.hand_back_attempt", counting_hand_back):
        turns.start(TurnRequest(blocked_user.id, blocked_conv.id, _Origin(), in_flight))
        loop_task = asyncio.create_task(runner._claim_loop())
        try:
            await asyncio.sleep(1.0)
            assert started == {} and len(hand_backs) == 1  # blocked, handed back once, no spin
            freed_at = asyncio.get_running_loop().time()
            release.set()
            for _ in range(100):
                if len(started) == 2:
                    break
                await asyncio.sleep(0.05)
        finally:
            runner._closing = True
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
            await idle(turns)
    assert set(started) == {first.id, second.id}
    assert max(started.values()) - freed_at < 3.0, "waited for the poll"
    assert len(hand_backs) == 1
