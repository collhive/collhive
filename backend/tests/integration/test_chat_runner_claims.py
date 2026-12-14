# ruff: noqa: F811 - the shared fixtures are imported by name
"""A turn that lost its claim, health that
does not mistake a user's own limit for a stall, a Retry that does not replay an
older attempt's checkpoint, a Stop that beats the queueing, a shutdown cancel
that hands back, a new prompt that announces the put-back, and a hand-back that never started."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from backend.agents.resume import ResumeState
from backend.db.models.conversations import Message
from backend.main import create_app
from backend.services import chat_runners as presence
from backend.services import turn_heartbeat
from backend.services._conversations_crypto import encrypt_message_content
from backend.services._conversations_persistence import claim_turn, load_queued_target
from backend.services.turn_heartbeat import drain_attempt_ends
from backend.services.turn_queue import hand_back_turn, queued_wait_reason
from backend.tests.fixtures.chat_queue import intake, run_queued
from backend.tests.fixtures.reaped_engine import EXPECTED_STRANDED, STRANDED, Stranded
from backend.tests.fixtures.waits import DEFAULT_WAIT_SECONDS, idle
from backend.tests.integration.test_bus_two_processes import Node, nodes, settled  # noqa: F401
from backend.tests.integration.test_chat_runner_queue import (
    GatedDispatches,
    age_the_beat,
    chat_runner_of,
    kill,
    patched_world,
    queued_row,
    row_of,
    world,
)
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    PROMPT,
    Viewer,
    _truncate_after,
    prompt_row,
    session_factory,
    until,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _fetch_messages,
    _make_conversation,
    _make_user,
)
from backend.tests.integration.test_paused_turns import Loop

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


def frame_for(conv) -> dict:
    return {"message": PROMPT, "conversation_id": str(conv.id)}


# --- a turn that lost its claim ------------------------------------------------------


def _excuse_checkpoint_begin_strand() -> None:
    """Count the one strand this test's claim-loss cancel can cause as expected.

    The cancel can land inside the BEGIN of ``write_turn_checkpoint``'s session. SQLAlchemy's
    asyncpg adapter marks a transaction started only after the BEGIN returns, so the rollback
    is then a no-op. Production is safe: SQLAlchemy treats ``CancelledError`` as an exit
    exception (``util/_concurrency_py3k.py::is_exit_exception``), so
    ``Connection._handle_dbapi_exception`` invalidates the connection and the pool discards it
    (measured through ``AsyncSessionLocal``'s engine settings, ``pool_size=1``: 60 cancels at
    random points of the BEGIN left no checkout in a transaction and no idle-in-transaction
    backend). The test strands only because ``_PerCallSessionFactory`` builds a COLD engine
    per session, and a cancel on an engine's FIRST connection is not invalidated; the app's
    engine is always warm (the startup probe, ``backend/db/startup_probe.py``, ``main.py``,
    ``worker.py``). So it is moved to ``EXPECTED_STRANDED`` (counted in the run's summary),
    by root coroutine AND opening site, never by the test alone: any other strand still fails.
    """

    def is_it(e: Stranded) -> bool:
        return e.root == "_ToolCallProcessor._call_tool" and (
            "turn_heartbeat.py:" in e.opened_at.split(" < ")[0]
            and e.opened_at.split(" < ")[0].endswith(":write_turn_checkpoint")
        )

    EXPECTED_STRANDED.extend(e for e in STRANDED if is_it(e))
    STRANDED[:] = [e for e in STRANDED if not is_it(e)]


@pytest.mark.asyncio
async def test_a_turn_that_lost_its_claim_stores_nothing_and_dispatches_nothing_more(
    nodes, session_factory
):
    a, b = nodes
    user, conv = await world(session_factory)
    origin = Viewer()
    loop, dispatches = Loop(calls=3), GatedDispatches(block_on=1)
    starved = asyncio.Event()
    real_touch = turn_heartbeat.touch_turn_heartbeat
    real_start = turn_heartbeat.start_turn_heartbeat

    async def starved_touch(message_id, claim):
        await starved.wait()  # the process is starved: its beats do not land
        return await real_touch(message_id, claim)

    def fast_beats(message_id, claim, **kw):
        return real_start(message_id, claim, interval_seconds=0.1, **kw)

    p1, p2 = patched_world(loop, dispatches)
    with (
        p1,
        p2,
        patch("backend.services.turn_heartbeat.touch_turn_heartbeat", starved_touch),
        patch("backend.api.chat.start_turn_heartbeat", fast_beats),
    ):
        await intake(a.runner, session_factory, user, Viewer(), frame_for(conv))
        await b.runner.watch(user.id, conv.id, origin)
        assert await chat_runner_of(a).claim_available() == 1
        await asyncio.wait_for(dispatches.reached.wait(), 10)  # call 1 in flight on A
        # A is judged dead (no beat for 75 s) and the turn is put back on the queue.
        await age_the_beat(session_factory, conv.id)
        outcome = await chat_runner_of(b).sweep_dead_turns() or None
        assert (await prompt_row(session_factory, conv.id)).turn_requeues == 1, outcome
        # A wakes up: its beat finds the claim gone, and its call returns.
        starved.set()
        dispatches.gate.set()
        await idle(a.runner)
        await settled(a.runner)
        # It stored no answer and sent nothing after the loss.
        assert dispatches.args == [0, 1]
        assert [m.role for m in await _fetch_messages(session_factory, conv.id)] == ["user"]
        assert (await prompt_row(session_factory, conv.id)).turn_status == "queued"
        # The run that holds the claim now is the only one that answers.
        dispatches.block_on = None
        assert await chat_runner_of(b).claim_available() == 1
        await until(lambda: origin.of_type("response") != [])
        await idle(b.runner)
    assert dispatches.args == [0, 1, 2]
    roles = [m.role for m in await _fetch_messages(session_factory, conv.id)]
    assert roles == ["user", "assistant"]  # exactly one answer
    _excuse_checkpoint_begin_strand()


@pytest.mark.asyncio
async def test_a_beat_that_matches_no_row_reports_the_claim_lost(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    row = await queued_row(session_factory, user.id, conv.id, status="running")
    assert await turn_heartbeat.touch_turn_heartbeat(row.id, row.heartbeat_claim) is True
    assert await turn_heartbeat.touch_turn_heartbeat(row.id, uuid.uuid4()) is False


# --- health ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_users_wait_behind_their_own_limit_is_not_a_stalled_queue(session_factory):
    from backend.services.health import check_chat_runner

    user = await _make_user(session_factory)
    c1 = await _make_conversation(session_factory, user.id)
    c2 = await _make_conversation(session_factory, user.id)
    await queued_row(session_factory, user.id, c1.id, status="running")
    await queued_row(session_factory, user.id, c2.id, age_seconds=120)
    await presence.register_runner(uuid.uuid4(), "runner-1", 32)
    with patch("backend.services.chat_turn.get_user_running_turns_limit", return_value=1):
        assert await queued_wait_reason(user.id) == "user_limit"
        # (The health check's own 2 s timeout is production's; this test is about the verdict, so
        # it gets a deadline fit for a loaded host - a timeout is "down", not "not stalled".)
        assert (
            await check_chat_runner(timeout_s=DEFAULT_WAIT_SECONDS) is True
        )  # a runner is up, 31 slots free
        overview = await presence.runner_overview()
        assert overview.queued_turns == 1 and overview.oldest_wait_seconds >= 120
        assert overview.stalled is False and overview.healthy is True


@pytest.mark.asyncio
async def test_a_real_stall_an_under_limit_user_waiting_past_the_threshold_is_degraded(
    session_factory,
):
    from backend.services.health import check_chat_runner

    user = await _make_user(session_factory)
    other = await _make_user(session_factory)
    c1 = await _make_conversation(session_factory, user.id)
    c2 = await _make_conversation(session_factory, user.id)
    c3 = await _make_conversation(session_factory, other.id)
    await queued_row(session_factory, user.id, c1.id, status="running")
    await queued_row(session_factory, user.id, c2.id, age_seconds=10)  # at their limit, young
    await queued_row(session_factory, other.id, c3.id, age_seconds=120)  # under theirs, stalled
    await presence.register_runner(uuid.uuid4(), "runner-1", 32)
    with patch("backend.services.chat_turn.get_user_running_turns_limit", return_value=1):
        assert await check_chat_runner(timeout_s=DEFAULT_WAIT_SECONDS) is False
        assert (await presence.runner_overview()).stalled is True


def test_liveness_probe_ignores_the_runner_check_and_the_full_one_reports_it():
    client = TestClient(create_app())
    live = client.get("/api/health?probe=liveness").json()
    assert live["status"] == "ok" and set(live["checks"]) == {"database", "bus"}
    full = client.get("/api/health").json()
    assert full["status"] == "degraded" and full["checks"]["chat_runner"] == "down"


# --- a Retry does not replay an older attempt's checkpoint -----------------------


@pytest.mark.asyncio
async def test_a_requeued_retry_starts_fresh_not_from_an_older_attempts_checkpoint(
    session_factory,
):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    row = await queued_row(session_factory, user.id, conv.id, status="ended")
    old = ResumeState(persona_id=uuid.uuid4(), skill_id=uuid.uuid4(), calls_made=3, calls=())
    async with session_factory() as s:
        await s.execute(
            update(Message)
            .where(Message.id == row.id)
            .values(
                heartbeat_ended=True,
                turn_checkpoint=await encrypt_message_content(s, old.dumps(), user.id),
            )
        )
        await s.commit()
    async with session_factory() as s:
        msg = (await s.execute(select(Message).where(Message.id == row.id))).scalar_one()
        token = await claim_turn(s, msg)
        await s.commit()
    assert token is not None
    assert (await row_of(session_factory, row.id)).turn_checkpoint is None  # cleared by the claim
    # The Retry is queued and its runner stops before the first call: put back.
    assert await _enqueue_then_take_and_hand_back(session_factory, row.id, token)
    async with session_factory() as s:
        row_now = await row_of(session_factory, row.id)
        assert not (row_now.turn_request or {}).get("continued")  # no checkpoint -> not continued
        *_rest, state = await load_queued_target(
            s, conv.id, user.id, row.id, row_now.heartbeat_claim, kind="retry", continued=False
        )
    assert state is None


async def _enqueue_then_take_and_hand_back(maker, message_id, claim) -> bool:
    from backend.services.turn_queue import claim_next_turn, enqueue_attempt

    assert await enqueue_attempt(message_id, claim, {"kind": "retry"})
    taken = await claim_next_turn(uuid.uuid4(), 5)
    assert taken is not None and taken.message_id == message_id
    return await hand_back_turn(message_id, taken.claim)


@pytest.mark.asyncio
async def test_continued_is_set_only_when_the_attempt_wrote_a_checkpoint(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    plain = await queued_row(session_factory, user.id, conv.id, status="running")
    assert await hand_back_turn(plain.id, plain.heartbeat_claim)
    assert not (await row_of(session_factory, plain.id)).turn_request.get("continued")
    conv2 = await _make_conversation(session_factory, user.id)
    with_cp = await queued_row(session_factory, user.id, conv2.id, status="running")
    async with session_factory() as s:
        await s.execute(
            update(Message)
            .where(Message.id == with_cp.id)
            .values(turn_checkpoint=await encrypt_message_content(s, "{}", user.id))
        )
        await s.commit()
    assert await hand_back_turn(with_cp.id, with_cp.heartbeat_claim)
    assert (await row_of(session_factory, with_cp.id)).turn_request["continued"] is True


# --- a Stop pressed right after Send ----------------------------------------------


@pytest.mark.asyncio
async def test_a_stop_that_arrives_before_the_attempt_is_queued_ends_it_as_stopped(
    nodes, session_factory
):
    a, _b = nodes
    user, conv = await world(session_factory)
    origin = Viewer()
    await intake(
        a.runner, session_factory, user, origin, frame_for(conv), stop_requested=lambda _c: True
    )
    await until(lambda: origin.of_type("error") != [])
    assert origin.of_type("error")[0]["code"] == "stopped"
    assert await chat_runner_of(a).claim_available() == 0  # nothing left to run
    assert (await prompt_row(session_factory, conv.id)).turn_status == "ended"
    assert [m.role for m in await _fetch_messages(session_factory, conv.id)] == [
        "user",
        "assistant",
    ]  # the prompt and the stopped reply (Retry)


# --- a shutdown cancel before the main block --------------------------------------


@pytest.mark.asyncio
async def test_a_shutdown_cancel_before_the_turns_main_block_hands_it_back(nodes, session_factory):
    a, _b = nodes
    user, conv = await world(session_factory)
    await intake(a.runner, session_factory, user, Viewer(), frame_for(conv))
    reached = asyncio.Event()

    async def stuck(*_a, **_kw):
        reached.set()
        await asyncio.sleep(60)

    with patch("backend.api.chat.set_turn_frame_id", stuck):
        assert await chat_runner_of(a).claim_available() == 1
        await asyncio.wait_for(reached.wait(), 10)
        await a.runner.shutdown(0.05)  # the process stops; the turn is cancelled right there
    # The hand-back is a write in a task of its own, shielded from the cancel (see
    # `hand_back_attempt`); `shutdown` waits at most 0.5 s for it (`_drain`), while
    # `ChatRunner.stop` also drains it (`drain_attempt_ends`). Wait for it explicitly
    # instead of racing the row read.
    await drain_attempt_ends(timeout=10)
    row = await prompt_row(session_factory, conv.id)
    assert row.turn_status == "queued" and row.turn_requeues == 0  # handed back, uncounted
    assert row.turn_request is not None  # still waiting for a runner


# --- a new prompt that lands on a dead turn announces the put-back ----------------


@pytest.mark.asyncio
async def test_a_new_prompt_on_a_dead_turn_announces_that_the_old_turn_waits_again(
    nodes, session_factory
):
    a, _b = nodes
    user, conv = await world(session_factory)
    dead = await queued_row(session_factory, user.id, conv.id, status="running")
    await age_the_beat(session_factory, conv.id)
    origin = Viewer()
    await a.runner.watch(user.id, conv.id, origin)
    await intake(a.runner, session_factory, user, origin, frame_for(conv))
    assert [f["code"] for f in origin.of_type("error")] == ["turn_in_progress"]
    await until(lambda: any(f.get("status") == "queued" for f in origin.of_type("turn_state")))
    assert (await row_of(session_factory, dead.id)).turn_status == "queued"


# --- a hand-back --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_hand_back_that_never_started_keeps_its_place_in_line(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    row = await queued_row(session_factory, user.id, conv.id, status="running", age_seconds=500)
    before = (await row_of(session_factory, row.id)).turn_queued_at
    assert await hand_back_turn(row.id, row.heartbeat_claim, keep_place=True)
    assert (await row_of(session_factory, row.id)).turn_queued_at == before
    conv2 = await _make_conversation(session_factory, user.id)
    row2 = await queued_row(session_factory, user.id, conv2.id, status="running", age_seconds=500)
    before2 = (await row_of(session_factory, row2.id)).turn_queued_at
    assert await hand_back_turn(row2.id, row2.heartbeat_claim)
    assert (await row_of(session_factory, row2.id)).turn_queued_at > before2 + timedelta(
        seconds=400
    )


@pytest.mark.asyncio
async def test_a_graceful_hand_back_tells_the_watchers_the_turn_waits_again(nodes, session_factory):
    a, b = nodes
    user, conv = await world(session_factory)
    origin = Viewer()
    loop, dispatches = Loop(calls=3), GatedDispatches(block_on=1)
    p1, p2 = patched_world(loop, dispatches)
    with p1, p2:
        await intake(a.runner, session_factory, user, Viewer(), frame_for(conv))
        await b.runner.watch(user.id, conv.id, origin)
        runner_a = chat_runner_of(a, poll_seconds=30.0)
        await runner_a.start()
        await run_queued(a.runner)
        await asyncio.wait_for(dispatches.reached.wait(), 10)
        await runner_a.stop(0.1)
        await until(
            lambda: [f["status"] for f in origin.of_type("turn_state")][-1:] == ["queued"],
            timeout=10,
        )
    assert kill  # (imported for the sibling tests)
