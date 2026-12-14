"""A running chat turn's heartbeat, and the ↻ Retry rule on it.

A turn stamps its prompt's ``messages.heartbeat_at`` from a task of its own
(``backend.services.turn_heartbeat``), at once and then every interval, and
stops when the turn ends. ``retry_eligibility`` refuses ↻ Retry of a prompt
with no recorded outcome while that heartbeat is fresh, allows it once it is
stale, and keeps the 30-minute rule for a prompt with no heartbeat. Covered:

- the rule: a live turn is refused (even past 30 minutes, the bug); a
  stale heartbeat is allowed; an ended turn behaves as before; a NULL
  heartbeat falls back to the 30-minute rule — listing and enforcement
  alike;
- the task stops however the turn ends (answer, error, cancel, socket
  close, a pause that timed out), and no beat lands after it;
- it keeps beating through a model retry wait and the pause;
- a failing beat never fails the turn;
- it holds no connection "idle in transaction" between beats
  (``pg_stat_activity``, like ``test_retry_wait_holds_no_connection.py``);
- it writes no trace row and sends no frame, though it copies the turn's
  context.

Committed sessions throughout: the heartbeat's own connection must see the
prompt (``patch_writer_session`` gives it a fresh connection per beat).
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
from fastapi import WebSocketDisconnect
from sqlalchemy import func, select, update
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.agents.llm import LLMTransientError
from backend.agents.supervisor import SupervisorResult
from backend.api.ws_router import PendingReplyRegistry
from backend.constants import CHAT_TURN_HEARTBEAT_STALE_SECONDS, CHAT_TURN_MAX_RUNNING_SECONDS
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import Message
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.providers import retry_transport
from backend.services import turn_heartbeat
from backend.services._conversations_persistence import (
    RetryNotAllowed,
    load_retry_target,
    retry_eligibility,
)
from backend.telemetry.writer import drain_pending_writes
from backend.tests.integration.test_failed_turn_persistence import (
    FakeWebSocket,
    _drain_background_tasks,
    _make_conversation,
    _make_user,
    _patched_supervisor,
)
from backend.tests.integration.test_retry_eligibility import _latest_retry, _store_prompt_only
from backend.tests.integration.test_retry_of import _frame, _Recorder, _turn

pytestmark = pytest.mark.usefixtures("persona_selection_held_live")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

# Fast beats for the tests (production: CHAT_TURN_HEARTBEAT_INTERVAL_SECONDS).
_BEAT = 0.1
# The longest a test watches for beats, and so the length of the waits it
# watches them through.
_OBSERVE_FOR = 3.0


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _set_heartbeat(maker, message_id, *, ago: timedelta | None) -> None:
    async with maker() as s:
        await s.execute(
            update(Message)
            .where(Message.id == message_id)
            .values(heartbeat_at=None if ago is None else func.clock_timestamp() - ago)
        )
        await s.commit()


async def _claim_of(maker, message_id) -> uuid.UUID | None:
    async with maker() as s:
        return (
            await s.execute(select(Message.heartbeat_claim).where(Message.id == message_id))
        ).scalar_one()


async def _claim(maker, message_id) -> uuid.UUID:
    """Give *message_id* a fresh claim (as a turn's claim would), and return
    its token — for tests that drive the heartbeat directly."""
    token = uuid.uuid4()
    async with maker() as s:
        await s.execute(
            update(Message)
            .where(Message.id == message_id)
            .values(heartbeat_claim=token, heartbeat_ended=False)
        )
        await s.commit()
    return token


async def _ended_of(maker, message_id) -> bool:
    async with maker() as s:
        return (
            await s.execute(select(Message.heartbeat_ended).where(Message.id == message_id))
        ).scalar_one()


async def _heartbeat_of(maker, message_id) -> datetime | None:
    async with maker() as s:
        return (
            await s.execute(select(Message.heartbeat_at).where(Message.id == message_id))
        ).scalar_one()


async def _decisions(maker, user, conv_id, prompt_id) -> tuple[bool, bool, bool, bool]:
    """(listing allowed, listing running, enforced, shared rule). The
    enforcement claims the prompt when it allows it;
    its stamp is put back, so the test goes on from the state it set."""
    _p, retry = await _latest_retry(user, conv_id)
    async with maker() as s:
        shared = await retry_eligibility(s, conv_id, await s.get(Message, prompt_id))
    before = await _heartbeat_of(maker, prompt_id)
    ended_before = await _ended_of(maker, prompt_id)
    claim_before = await _claim_of(maker, prompt_id)
    async with maker() as s:
        try:
            await load_retry_target(s, conv_id, user.id, prompt_id)
            enforced = True
        except RetryNotAllowed:
            enforced = False
    async with maker() as s:
        await s.execute(
            update(Message)
            .where(Message.id == prompt_id)
            .values(heartbeat_at=before, heartbeat_ended=ended_before, heartbeat_claim=claim_before)
        )
        await s.commit()
    return retry.allowed, retry.running, enforced, shared.allowed


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_live_turn_is_refused_even_past_the_old_age_bound(session_factory):
    """The bug: a turn still waiting on retries past 30 minutes was
    retryable from another device. A fresh heartbeat refuses it."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _store_prompt_only(
        session_factory,
        user,
        conv.id,
        age=timedelta(seconds=CHAT_TURN_MAX_RUNNING_SECONDS + 600),
    )
    await _set_heartbeat(session_factory, prompt.id, ago=timedelta(seconds=10))

    assert await _decisions(session_factory, user, conv.id, prompt.id) == (
        False,
        True,
        False,
        False,
    )
    sup = _Recorder()
    ws = await _turn(session_factory, user, _frame(conv.id, retry_of=prompt.id), sup)
    assert [f["code"] for f in ws.frames_of_type("error")] == ["retry_not_allowed"]
    assert sup.calls == []


@pytest.mark.asyncio
async def test_a_stale_heartbeat_is_retryable(session_factory):
    """The process running the turn is gone (a crash mid-turn): ↻ Retry is
    allowed once the heartbeat is stale, long before 30 minutes."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _store_prompt_only(session_factory, user, conv.id, age=timedelta(minutes=5))
    await _set_heartbeat(
        session_factory, prompt.id, ago=timedelta(seconds=CHAT_TURN_HEARTBEAT_STALE_SECONDS + 5)
    )

    assert await _decisions(session_factory, user, conv.id, prompt.id) == (True, False, True, True)
    ok = _Recorder(SupervisorResult(response="answered at last"))
    ws, started, _outcome = await _drive(
        session_factory, user, _frame(conv.id, retry_of=prompt.id), ok
    )
    assert ws.frames_of_type("error") == []
    assert len(ok.calls) == 1
    assert started.done_at_end == [True]  # the retry's own heartbeat, stopped
    await _drain_background_tasks()


@pytest.mark.asyncio
async def test_an_ended_turn_is_decided_as_before_whatever_its_heartbeat(session_factory):
    """A failed turn wrote its audit row: retryable at once, though its
    heartbeat (stamped by the real turn) is still fresh."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    _ws, started, _outcome = await _drive(
        session_factory, user, _frame(conv.id), await _a_long_turn_then(_error)
    )
    assert started.done_at_end == [True]
    await _drain_background_tasks()
    prompt, _retry = await _latest_retry(user, conv.id)
    beat = await _heartbeat_of(session_factory, prompt.id)
    assert beat is not None  # the real turn beat on its prompt
    assert await _decisions(session_factory, user, conv.id, prompt.id) == (True, False, True, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("age", "allowed"),
    [
        (timedelta(seconds=5), False),
        (timedelta(seconds=CHAT_TURN_MAX_RUNNING_SECONDS + 5), True),
    ],
)
async def test_a_prompt_with_no_heartbeat_keeps_the_30_minute_rule(session_factory, age, allowed):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _store_prompt_only(session_factory, user, conv.id, age=age)
    assert await _heartbeat_of(session_factory, prompt.id) is None
    assert await _decisions(session_factory, user, conv.id, prompt.id) == (
        allowed,
        not allowed,
        allowed,
        allowed,
    )


@pytest.mark.asyncio
async def test_the_check_is_a_pure_read(session_factory):
    """Multi-replica safety rests on this: any process may judge a turn
    another runs, and judging it never writes the heartbeat."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _store_prompt_only(session_factory, user, conv.id, age=timedelta(minutes=5))
    await _set_heartbeat(session_factory, prompt.id, ago=timedelta(seconds=10))
    before = await _heartbeat_of(session_factory, prompt.id)
    await _decisions(session_factory, user, conv.id, prompt.id)
    assert await _heartbeat_of(session_factory, prompt.id) == before


# ---------------------------------------------------------------------------
# The writer: one task per turn, stopped however the turn ends
# ---------------------------------------------------------------------------


class _Started:
    """Wraps `start_turn_heartbeat` as imported by chat.py: fast beats, and
    the task kept for the test to inspect."""

    def __init__(self) -> None:
        self.tasks: list[asyncio.Task] = []
        self.done_at_end: list[bool] = []
        self._real = turn_heartbeat.start_turn_heartbeat

    def __call__(self, message_id, claim, **kwargs):
        heartbeat = self._real(message_id, claim, interval_seconds=_BEAT, **kwargs)
        self.tasks.append(heartbeat.task)
        return heartbeat


async def _drive(maker, user, frame, run_impl, *, pending_replies=None):
    """`_process_turn` with fast beats; returns (ws, started, outcome). The
    tasks are checked BEFORE draining background work — a heartbeat left
    running would otherwise hang the drain."""
    from backend.api import chat as chat_module

    started = _Started()
    ws = FakeWebSocket()
    outcome: BaseException | None = None

    async def _impl(**kwargs):
        result = run_impl(**kwargs)
        return await result if hasattr(result, "__await__") else result

    with (
        patch("backend.api.chat.start_turn_heartbeat", started),
        _patched_supervisor(_impl),
    ):
        async with maker() as db:
            try:
                await chat_module._process_turn(ws, user, db, frame, pending_replies)
            except BaseException as exc:  # a cancel, a disconnect re-raised
                outcome = exc
    # Whether each heartbeat had stopped when its turn returned; one still
    # running is then cancelled here, so a regression fails the test's
    # assertion instead of hanging every later drain of background tasks.
    started.done_at_end = [task.done() for task in started.tasks]
    for task in started.tasks:
        task.cancel()
    return ws, started, outcome


async def _beats_while(maker, message_id, waiting: asyncio.Future | None = None) -> set[datetime]:
    """The distinct heartbeat stamps seen while *waiting* is not done (or,
    without one, at all) — until two are seen, within a generous deadline
    so a loaded box (a fresh test connection per beat) does not flake it."""
    seen: set[datetime] = set()
    deadline = asyncio.get_running_loop().time() + _OBSERVE_FOR
    while len(seen) < 2 and asyncio.get_running_loop().time() < deadline:
        if waiting is not None and waiting.done():
            break
        beat = await _heartbeat_of(maker, message_id)
        if beat is not None and (waiting is None or not waiting.done()):
            seen.add(beat)
        await asyncio.sleep(_BEAT / 2)
    return seen


def _answer(**_kw):
    return SupervisorResult(response="done")


def _error(**_kw):
    raise LLMTransientError("gpt-x", status_code=503, attempts=2)


def _cancel(**_kw):
    raise asyncio.CancelledError


def _disconnect(**_kw):
    raise WebSocketDisconnect(code=1006)


async def _a_long_turn_then(end):
    """A turn that runs a few beats, then ends by *end*."""

    async def run(**kw):
        await asyncio.sleep(_BEAT * 4)
        return end(**kw)

    return run


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["answer", "error", "cancel", "socket_close"])
async def test_the_heartbeat_stops_however_the_turn_ends(session_factory, ending):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    end = {"answer": _answer, "error": _error, "cancel": _cancel, "socket_close": _disconnect}[
        ending
    ]
    ws, started, outcome = await _drive(
        session_factory, user, _frame(conv.id), await _a_long_turn_then(end)
    )
    assert started.done_at_end == [True], "the heartbeat outlived its turn"
    assert isinstance(outcome, asyncio.CancelledError) == (ending == "cancel")

    prompt_id = (await _latest_retry(user, conv.id) if ending != "cancel" else (None, None))[0]
    if prompt_id is None:  # the cancelled turn's prompt, read directly
        async with session_factory() as s:
            prompt_id = (
                await s.execute(
                    select(Message.id).where(
                        Message.conversation_id == conv.id, Message.role == "user"
                    )
                )
            ).scalar_one()
    else:
        prompt_id = prompt_id.id
    last = await _heartbeat_of(session_factory, prompt_id)
    assert last is not None  # it did beat while the turn ran
    assert await _ended_of(session_factory, prompt_id) is True  # and its attempt ended
    await asyncio.sleep(_BEAT * 4)
    assert await _heartbeat_of(session_factory, prompt_id) == last  # and never after
    await _drain_background_tasks()


@pytest.mark.asyncio
async def test_the_heartbeat_beats_through_a_model_retry_wait(session_factory):
    """The run waits in the retry transport's own wait (`_sleep`); the
    heartbeat, a task of its own, keeps stamping meanwhile."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    seen: set[datetime] = set()

    async def run(**_kw):
        prompt_id = await _only_prompt(session_factory, conv.id)
        waiting = asyncio.create_task(retry_transport._sleep(_OBSERVE_FOR + 1))
        seen.update(await _beats_while(session_factory, prompt_id, waiting))
        assert not waiting.done()  # every beat counted landed during the wait
        waiting.cancel()
        return SupervisorResult(response="done")

    ws, started, outcome = await _drive(session_factory, user, _frame(conv.id), run)
    assert outcome is None and ws.frames_of_type("response")
    assert len(seen) >= 2, f"the heartbeat did not keep beating: {seen}"
    assert started.done_at_end == [True]
    await _drain_background_tasks()


@pytest.mark.asyncio
async def test_the_soft_limit_pause_stops_the_heartbeat_and_nothing_revives_it(session_factory):
    """The soft-limit pause no longer waits inside the turn - the
    turn pauses and ENDS, so its heartbeat stops with it. A paused prompt has
    no heartbeat at all (it is judged by its `paused` status, never a stamp),
    and no beat lands after the pause."""
    from backend.agents.resume import turn_gathered

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async def run(**kw):
        turn_gathered.get().persona_id = uuid.uuid4()
        await kw["ask_to_continue"](3, 3, 10)
        raise AssertionError("the ask must pause the turn")

    ws, started, outcome = await _drive(
        session_factory, user, _frame(conv.id), run, pending_replies=PendingReplyRegistry()
    )
    assert ws.frames_of_type("tool_limit_prompt"), "the pause never asked"
    assert outcome is None and started.done_at_end == [True]
    await _drain_background_tasks()
    prompt_id = await _only_prompt(session_factory, conv.id)
    async with session_factory() as s:
        before = (await s.execute(select(Message).where(Message.id == prompt_id))).scalar_one()
        assert before.turn_status == "paused" and before.heartbeat_ended is True
        stamp = before.heartbeat_at
    await asyncio.sleep(_BEAT * 4)
    async with session_factory() as s:
        after = (await s.execute(select(Message).where(Message.id == prompt_id))).scalar_one()
    assert after.heartbeat_at == stamp, "a beat landed after the pause"
    assert after.turn_status == "paused"


@pytest.mark.asyncio
async def test_a_failing_heartbeat_never_fails_the_turn(session_factory, caplog):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    caplog.set_level(logging.WARNING, logger="backend.services.turn_heartbeat")

    async def broken(_message_id):
        raise RuntimeError("database unreachable")

    with patch("backend.services.turn_heartbeat.touch_turn_heartbeat", broken):
        ws, started, outcome = await _drive(
            session_factory, user, _frame(conv.id), await _a_long_turn_then(_answer)
        )
    assert outcome is None
    assert [f["content"] for f in ws.frames_of_type("response")] == ["done"]
    assert ws.frames_of_type("error") == []
    failures = [r for r in caplog.records if "Turn heartbeat write failed" in r.getMessage()]
    assert len(failures) >= 2, "the loop stopped after its first failure"
    assert started.done_at_end == [True]
    await _drain_background_tasks()


async def _only_prompt(maker, conversation_id):
    async with maker() as s:
        return (
            await s.execute(
                select(Message.id).where(
                    Message.conversation_id == conversation_id, Message.role == "user"
                )
            )
        ).scalar_one()


# ---------------------------------------------------------------------------
# No connection held, no trace, no frame
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_heartbeat_holds_no_connection_idle_in_a_transaction(session_factory):
    """Observed in `pg_stat_activity` from a connection of its own, WHILE a
    beat's session is open (between its UPDATE and its commit — the probe
    sees it "idle in transaction", so it can see one) and right after its
    commit: by then that connection is out of its transaction, and nothing
    but the turn's own session (which the stand-in run leaves as it is) is
    "idle in transaction". A beat that never commits never reaches the
    second sample, and the turn's wait for it fails."""
    import backend.services.turn_heartbeat as heartbeat_module

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    observer = create_async_engine(ASYNC_URL, poolclass=NullPool)
    beat_done = asyncio.Event()
    while_open: list[str | None] = []
    after_commit: list[str | None] = []
    others_after_commit: list[int] = []
    turn_pid: list[int] = []

    async def state_of(pid: int) -> str | None:
        async with observer.connect() as conn:
            return (
                await conn.execute(
                    sql_text("SELECT state FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}
                )
            ).scalar_one_or_none()

    async def others_idle_in_transaction(beat_pid: int) -> int:
        await drain_pending_writes()
        async with observer.connect() as conn:
            return (
                await conn.execute(
                    sql_text(
                        "SELECT count(*) FROM pg_stat_activity"
                        " WHERE datname = current_database()"
                        " AND state = 'idle in transaction'"
                        " AND pid <> pg_backend_pid() AND pid <> ALL(:skip)"
                    ),
                    {"skip": [beat_pid, *turn_pid]},
                )
            ).scalar_one()

    class _ObservedSession:
        def __init__(self, inner) -> None:
            self._inner = inner
            self.pid: int | None = None

        async def execute(self, *args, **kwargs):
            result = await self._inner.execute(*args, **kwargs)
            self.pid = (await self._inner.execute(sql_text("SELECT pg_backend_pid()"))).scalar_one()
            while_open.append(await state_of(self.pid))
            return result

        async def commit(self) -> None:
            await self._inner.commit()
            after_commit.append(await state_of(self.pid))
            # (The write that stores the attempt's frame id
            # commits through this same module before the stand-in run has told us
            # the turn's own connection: the turn's session is then the one
            # "other" idle in a transaction, so only samples taken once it is known
            # count.)
            if turn_pid:
                others_after_commit.append(await others_idle_in_transaction(self.pid))
            beat_done.set()

    class _ObservedFactory:
        def __init__(self, real) -> None:
            self._real = real

        def __call__(self):
            real_cm = self._real()

            class _Cm:
                async def __aenter__(self_inner):
                    return _ObservedSession(await real_cm.__aenter__())

                async def __aexit__(self_inner, *exc):
                    return await real_cm.__aexit__(*exc)

            return _Cm()

    async def run(**kw):
        turn_pid.append((await kw["db"].execute(sql_text("SELECT pg_backend_pid()"))).scalar_one())
        for _ in range(3):
            beat_done.clear()
            await asyncio.wait_for(beat_done.wait(), timeout=5)
        return SupervisorResult(response="done")

    try:
        with patch.object(
            heartbeat_module,
            "AsyncSessionLocal",
            _ObservedFactory(heartbeat_module.AsyncSessionLocal),
        ):
            ws, started, outcome = await _drive(session_factory, user, _frame(conv.id), run)
    finally:
        await observer.dispose()
    assert outcome is None and ws.frames_of_type("response")
    assert len(after_commit) >= 3
    assert len(others_after_commit) >= 2
    assert set(while_open) == {"idle in transaction"}  # the probe sees an open beat
    assert set(after_commit) == {"idle"}  # out of its transaction at once
    assert set(others_after_commit) == {0}
    await _drain_background_tasks()


@pytest.mark.asyncio
async def test_a_missed_stop_still_ends_with_the_turn_task(session_factory):
    """The loop lives no longer than the task that started it: a turn that
    never stops its heartbeat cannot leave it beating forever."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _store_prompt_only(session_factory, user, conv.id, age=timedelta(seconds=1))
    started: list = []
    token = await _claim(session_factory, prompt.id)

    async def turn_that_forgets_to_stop() -> None:
        started.append(
            turn_heartbeat.start_turn_heartbeat(prompt.id, token, interval_seconds=_BEAT)
        )
        await asyncio.sleep(_BEAT * 2)

    await asyncio.create_task(turn_that_forgets_to_stop())
    (heartbeat,) = started
    await asyncio.wait({heartbeat.task}, timeout=_BEAT * 10)
    assert heartbeat.task.done()
    last = await _heartbeat_of(session_factory, prompt.id)
    await asyncio.sleep(_BEAT * 3)
    assert await _heartbeat_of(session_factory, prompt.id) == last


@pytest.mark.asyncio
async def test_the_heartbeat_writes_no_trace_row_and_sends_no_frame(session_factory):
    """It copies the turn's context — the trace and frame callbacks
    included — and must use none of them."""
    from backend.agents.llm import _text_chunk_cb
    from backend.telemetry.writer import _trace_stream_cb

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _store_prompt_only(session_factory, user, conv.id, age=timedelta(seconds=1))
    sent: list[tuple] = []

    async def record(*args, **kwargs):
        sent.append((args, kwargs))

    async with session_factory() as s:
        traces_before = (
            await s.execute(select(func.count()).select_from(AgentTraceEvent))
        ).scalar_one()
    trace_token = _trace_stream_cb.set(record)
    chunk_token = _text_chunk_cb.set(record)
    try:
        heartbeat = turn_heartbeat.start_turn_heartbeat(
            prompt.id, await _claim(session_factory, prompt.id), interval_seconds=_BEAT
        )
        seen = await _beats_while(session_factory, prompt.id)
        await turn_heartbeat.stop_turn_heartbeat(heartbeat)
    finally:
        _trace_stream_cb.reset(trace_token)
        _text_chunk_cb.reset(chunk_token)
    await drain_pending_writes()
    async with session_factory() as s:
        traces_after = (
            await s.execute(select(func.count()).select_from(AgentTraceEvent))
        ).scalar_one()
    assert len(seen) >= 2
    assert sent == []
    assert traces_after == traces_before
    assert heartbeat.task.done()


@pytest.mark.asyncio
async def test_the_first_beat_is_immediate(session_factory):
    """A turn's prompt carries a heartbeat as soon as its turn starts, not
    one interval later."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _store_prompt_only(session_factory, user, conv.id, age=timedelta(seconds=1))
    heartbeat = turn_heartbeat.start_turn_heartbeat(
        prompt.id, await _claim(session_factory, prompt.id), interval_seconds=3600
    )
    try:
        for _ in range(50):
            if await _heartbeat_of(session_factory, prompt.id) is not None:
                break
            await asyncio.sleep(0.05)
        assert await _heartbeat_of(session_factory, prompt.id) is not None
    finally:
        await turn_heartbeat.stop_turn_heartbeat(heartbeat)
    assert heartbeat.task.done()
    assert datetime.now(UTC) - await _heartbeat_of(session_factory, prompt.id) < timedelta(
        seconds=30
    )


# ---------------------------------------------------------------------------
# The conversation read reports it (`heartbeat_age_ms`, `running`)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_read_reports_a_running_turn_with_its_server_side_age(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _store_prompt_only(
        session_factory, user, conv.id, age=timedelta(seconds=CHAT_TURN_MAX_RUNNING_SECONDS + 60)
    )
    await _set_heartbeat(session_factory, prompt.id, ago=timedelta(seconds=10))
    _p, retry = await _latest_retry(user, conv.id)
    assert (retry.allowed, retry.running) == (False, True)
    # Measured on the database's clock, from the stamp it wrote.
    assert 10_000 <= retry.heartbeat_age_ms < 15_000


@pytest.mark.asyncio
async def test_the_read_reports_a_stopped_turn(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _store_prompt_only(session_factory, user, conv.id, age=timedelta(minutes=20))
    await _set_heartbeat(session_factory, prompt.id, ago=timedelta(minutes=14))
    _p, retry = await _latest_retry(user, conv.id)
    assert (retry.allowed, retry.running) == (True, False)
    assert 14 * 60_000 <= retry.heartbeat_age_ms < 14 * 60_000 + 5_000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("age", "running"),
    [(timedelta(seconds=5), True), (timedelta(seconds=CHAT_TURN_MAX_RUNNING_SECONDS + 5), False)],
)
async def test_the_read_of_a_prompt_with_no_heartbeat_has_no_age(session_factory, age, running):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _store_prompt_only(session_factory, user, conv.id, age=age)
    _p, retry = await _latest_retry(user, conv.id)
    assert retry.heartbeat_age_ms is None
    assert retry.running is running


@pytest.mark.asyncio
async def test_the_read_of_an_ended_turn_has_no_age(session_factory):
    """A recorded outcome (here a failure) is no turn running elsewhere,
    whatever its heartbeat says."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    _ws, started, _outcome = await _drive(
        session_factory, user, _frame(conv.id), await _a_long_turn_then(_error)
    )
    await _drain_background_tasks()
    prompt, retry = await _latest_retry(user, conv.id)
    assert await _heartbeat_of(session_factory, prompt.id) is not None
    assert (retry.heartbeat_age_ms, retry.running) == (None, False)


# ---------------------------------------------------------------------------
# A ↻ Retry of a FAILED prompt is a running attempt too, and
# starting an attempt is an atomic claim
# ---------------------------------------------------------------------------


async def _failed_prompt(maker, user, conversation_id, *, failed_ago: timedelta) -> Message:
    """A prompt whose first attempt failed *failed_ago*: its error reply and
    that attempt's `error` audit row, both stamped then (database clock)."""
    from backend.db.constants import AuditStatus
    from backend.db.models.governance import AuditEvent
    from backend.services._conversations_crypto import encrypt_message_content

    audit_id = uuid.uuid4()
    async with maker() as s:
        prompt = Message(
            conversation_id=conversation_id,
            sequence=1,
            role="user",
            content=await encrypt_message_content(s, "bill them", user.id),
        )
        reply = Message(
            conversation_id=conversation_id,
            sequence=2,
            role="assistant",
            content=await encrypt_message_content(s, "The model is down.", user.id),
            audit_event_id=audit_id,
        )
        s.add_all([prompt, reply])
        s.add(
            AuditEvent(
                id=audit_id,
                user_id=user.id,
                user_role="user",
                status=AuditStatus.ERROR,
                conversation_id=conversation_id,
            )
        )
        await s.flush()
        then = func.clock_timestamp() - failed_ago
        await s.execute(
            update(Message)
            .where(Message.id == prompt.id)
            .values(created_at=then - timedelta(seconds=30))
        )
        await s.execute(update(Message).where(Message.id == reply.id).values(created_at=then))
        await s.execute(update(AuditEvent).where(AuditEvent.id == audit_id).values(timestamp=then))
        await s.commit()
        return prompt


@pytest.mark.asyncio
async def test_a_retry_of_a_failed_prompt_is_refused_while_it_beats(session_factory):
    """An error audit row and an error reply 9 minutes
    old, and a heartbeat 5 s old (a ↻ Retry running in another tab) — not
    retryable again, and the read says it is running; once stale, it is."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _failed_prompt(session_factory, user, conv.id, failed_ago=timedelta(minutes=9))
    assert await _decisions(session_factory, user, conv.id, prompt.id) == (True, False, True, True)

    await _set_heartbeat(session_factory, prompt.id, ago=timedelta(seconds=5))
    assert await _decisions(session_factory, user, conv.id, prompt.id) == (
        False,
        True,
        False,
        False,
    )
    _p, retry = await _latest_retry(user, conv.id)
    assert 5_000 <= retry.heartbeat_age_ms < 10_000

    await _set_heartbeat(
        session_factory, prompt.id, ago=timedelta(seconds=CHAT_TURN_HEARTBEAT_STALE_SECONDS + 5)
    )
    assert await _decisions(session_factory, user, conv.id, prompt.id) == (True, False, True, True)
    # (The read itself - `_decisions` makes one first - ends an attempt of a
    # prompt that stale (past the dead-after bound), so it reports
    # no age and not running.)
    _p, retry = await _latest_retry(user, conv.id)
    assert (retry.running, retry.heartbeat_age_ms) == (False, None)


@pytest.mark.asyncio
async def test_a_live_retry_in_one_tab_refuses_a_retry_from_another(session_factory):
    """End to end: the first attempt fails, tab A's ↻ Retry is running (in a
    model wait), tab B's ↻ Retry is refused and runs nothing; once tab A's
    retry fails too, ↻ Retry is offered again."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _drive(session_factory, user, _frame(conv.id), await _a_long_turn_then(_error))
    await _drain_background_tasks()
    prompt, retry = await _latest_retry(user, conv.id)
    assert retry.allowed

    release = asyncio.Event()
    entered = asyncio.Event()

    async def waiting_then_failing(**_kw):
        entered.set()
        await release.wait()
        raise LLMTransientError("gpt-x", status_code=503, attempts=2)

    tab_a = asyncio.create_task(
        _drive(session_factory, user, _frame(conv.id, retry_of=prompt.id), waiting_then_failing)
    )
    try:
        # Tab A's run has begun — and so has looked up the patched
        # Supervisor (a module global), before tab B patches it in turn.
        await asyncio.wait_for(entered.wait(), timeout=30)
        _p, retry = await _latest_retry(user, conv.id)
        assert (retry.allowed, retry.running) == (False, True)
        assert retry.heartbeat_age_ms is not None

        never = _Recorder()
        ws_b, _started, _outcome = await _drive(
            session_factory, user, _frame(conv.id, retry_of=prompt.id), never
        )
        assert [f["code"] for f in ws_b.frames_of_type("error")] == ["retry_not_allowed"]
        assert never.calls == []
    finally:
        release.set()
        await tab_a
    await _drain_background_tasks()
    _p, retry = await _latest_retry(user, conv.id)
    assert (retry.allowed, retry.running, retry.heartbeat_age_ms) == (True, False, None)


@pytest.mark.asyncio
async def test_two_concurrent_claims_exactly_one_wins(session_factory):
    """Two ↻ Retry frames that both passed the check: the guarded UPDATE
    lets one claim the prompt; the other, waiting on the row lock, re-checks
    against the winner's stamp and loses."""
    from backend.services._conversations_persistence import claim_turn

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _failed_prompt(session_factory, user, conv.id, failed_ago=timedelta(minutes=9))

    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as first, maker() as second:
            msg_1 = await first.get(Message, prompt.id)
            msg_2 = await second.get(Message, prompt.id)
            assert await claim_turn(first, msg_1) is not None  # holds the row lock
            racing = asyncio.create_task(claim_turn(second, msg_2))
            await asyncio.sleep(0.3)
            assert not racing.done(), "the second claim did not wait for the first"
            await first.commit()
            assert await asyncio.wait_for(racing, timeout=5) is None
            await second.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_retry_claims_the_prompt_so_a_second_retry_is_refused(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _failed_prompt(session_factory, user, conv.id, failed_ago=timedelta(minutes=9))
    async with session_factory() as s:
        await load_retry_target(s, conv.id, user.id, prompt.id)
    assert await _heartbeat_of(session_factory, prompt.id) is not None  # claimed, committed
    async with session_factory() as s:
        with pytest.raises(RetryNotAllowed):
            await load_retry_target(s, conv.id, user.id, prompt.id)


@pytest.mark.asyncio
async def test_a_new_prompt_is_stored_claimed(session_factory):
    """A turn's own prompt carries its first heartbeat from the moment it is
    stored, before the heartbeat task runs at all."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    seen: list = []

    async def run(**_kw):
        seen.append(
            await _heartbeat_of(session_factory, await _only_prompt(session_factory, conv.id))
        )
        return SupervisorResult(response="done")

    with patch("backend.api.chat.start_turn_heartbeat", lambda _mid, _claim, **_kw: _NoBeat()):
        from backend.api import chat as chat_module

        async with session_factory() as db:
            with _patched_supervisor(run):
                await chat_module._process_turn(FakeWebSocket(), user, db, _frame(conv.id))
    await _drain_background_tasks()
    assert seen and seen[0] is not None


class _NoBeat:
    """A heartbeat that never beats (to see what the stored prompt alone
    carries); `stop_turn_heartbeat` handles it like a real one."""

    def __init__(self) -> None:
        self.stop = asyncio.Event()
        self.task = asyncio.get_running_loop().create_future()
        self.task.set_result(None)


# ---------------------------------------------------------------------------
# Every exit of a claimed attempt ends it; liveness never
# reads outcomes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_retry_refused_after_its_claim_ends_the_attempt(session_factory):
    """m1': the retry claims the prompt, then the turn refuses it (the
    model cannot read its attachment) — no turn runs, so ↻ Retry is offered
    again at once and the read says it is not running."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _failed_prompt(session_factory, user, conv.id, failed_ago=timedelta(minutes=9))
    calls: list[int] = []

    async def refuse(*_a, **_kw):
        calls.append(1)
        if len(calls) == 1:
            return None  # the frame-level gate (no frame attachments)
        return ("model_no_image_support", "The current model doesn't support image input.")

    sup = _Recorder()
    with patch("backend.api.chat._attachment_modality_refusal", refuse):
        ws = await _turn(session_factory, user, _frame(conv.id, retry_of=prompt.id), sup)
    assert [f["code"] for f in ws.frames_of_type("error")] == ["model_no_image_support"]
    assert sup.calls == []
    assert await _ended_of(session_factory, prompt.id) is True

    _p, retry = await _latest_retry(user, conv.id)
    assert (retry.allowed, retry.running, retry.heartbeat_age_ms) == (True, False, None)
    ok = _Recorder(SupervisorResult(response="answered"))
    ws2 = await _turn(session_factory, user, _frame(conv.id, retry_of=prompt.id), ok)
    assert ws2.frames_of_type("error") == []
    assert len(ok.calls) == 1


@pytest.mark.asyncio
async def test_a_failure_between_the_claim_and_the_turn_ends_the_attempt(session_factory):
    """The history load raises after the retry's claim, before any turn
    runs: the attempt still ends."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _failed_prompt(session_factory, user, conv.id, failed_ago=timedelta(minutes=9))

    async def broken(*_a, **_kw):
        raise RuntimeError("history unreadable")

    with (
        patch("backend.api.chat.load_history_for_llm", broken),
        pytest.raises(RuntimeError),
    ):
        await _turn(session_factory, user, _frame(conv.id, retry_of=prompt.id), _Recorder())
    assert await _ended_of(session_factory, prompt.id) is True
    _p, retry = await _latest_retry(user, conv.id)
    assert (retry.allowed, retry.running) == (True, False)


@pytest.mark.asyncio
async def test_a_late_audit_row_never_ends_a_live_retry(session_factory):
    """m2': attempt 1's fire-and-forget audit row lands AFTER the retry's
    claim, while the retry lives — a third ↻ Retry is still refused."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _failed_prompt(session_factory, user, conv.id, failed_ago=timedelta(seconds=2))
    async with session_factory() as s:  # the retry's claim (its turn lives on)
        await load_retry_target(s, conv.id, user.id, prompt.id)
    async with session_factory() as s:  # attempt 1's audit row, only now
        await s.execute(
            update(AuditEvent)
            .where(AuditEvent.conversation_id == conv.id)
            .values(timestamp=func.clock_timestamp())
        )
        await s.commit()
    assert await _decisions(session_factory, user, conv.id, prompt.id) == (
        False,
        True,
        False,
        False,
    )


@pytest.mark.asyncio
async def test_a_crashed_attempt_writes_no_end_and_goes_stale(session_factory):
    """The process running the retry died: no end was written, so it reads
    running until its stamp is CHAT_TURN_HEARTBEAT_STALE_SECONDS old — then
    stopped, retryable."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _failed_prompt(session_factory, user, conv.id, failed_ago=timedelta(minutes=9))
    async with session_factory() as s:
        await load_retry_target(s, conv.id, user.id, prompt.id)
    assert await _ended_of(session_factory, prompt.id) is False
    assert (await _decisions(session_factory, user, conv.id, prompt.id))[:2] == (False, True)

    await _set_heartbeat(
        session_factory, prompt.id, ago=timedelta(seconds=CHAT_TURN_HEARTBEAT_STALE_SECONDS + 5)
    )
    assert await _decisions(session_factory, user, conv.id, prompt.id) == (True, False, True, True)
    # The read ends the dead attempt: past the dead-after bound
    # nothing is "last seen alive" any more - it is over, Retry/Continue offered.
    _p, retry = await _latest_retry(user, conv.id)
    assert (retry.running, retry.heartbeat_age_ms) == (False, None)
    assert retry.allowed is True


@pytest.mark.asyncio
async def test_the_end_write_survives_a_cancelled_caller(session_factory):
    """Shielded: the turn task cancelled while ending its attempt — the end
    still lands; the cancellation still propagates."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _store_prompt_only(session_factory, user, conv.id, age=timedelta(seconds=1))
    token = await _claim(session_factory, prompt.id)
    ending = asyncio.create_task(turn_heartbeat.end_turn_attempt(prompt.id, token))
    await asyncio.sleep(0)
    ending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await ending
    for _ in range(100):
        if await _ended_of(session_factory, prompt.id):
            break
        await asyncio.sleep(0.05)
    assert await _ended_of(session_factory, prompt.id) is True


@pytest.mark.asyncio
async def test_a_failed_end_write_is_logged_never_raised(session_factory, caplog):
    import backend.services.turn_heartbeat as heartbeat_module

    caplog.set_level(logging.WARNING, logger="backend.services.turn_heartbeat")

    def broken_factory():
        raise RuntimeError("no connection")

    with patch.object(heartbeat_module, "AsyncSessionLocal", broken_factory):
        await turn_heartbeat.end_turn_attempt(uuid.uuid4(), uuid.uuid4())
    assert any("end write failed" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# An older attempt never ends or refreshes a newer claim
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_late_end_of_an_old_attempt_never_ends_the_new_claim(session_factory):
    """m1'': attempt 1 is alive but went stale; attempt 2 claims over it;
    attempt 1's turn then ends — its end write must not end attempt 2, so a
    third ↻ Retry stays refused while attempt 2 lives."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _failed_prompt(session_factory, user, conv.id, failed_ago=timedelta(minutes=9))
    async with session_factory() as s:  # attempt 1's claim
        *_rest, claim_1 = await load_retry_target(s, conv.id, user.id, prompt.id)
    await _set_heartbeat(  # attempt 1 stalls: its stamp goes stale
        session_factory, prompt.id, ago=timedelta(seconds=CHAT_TURN_HEARTBEAT_STALE_SECONDS + 5)
    )
    async with session_factory() as s:  # attempt 2 claims over it
        *_rest, claim_2 = await load_retry_target(s, conv.id, user.id, prompt.id)
    assert claim_2 != claim_1

    await turn_heartbeat.end_turn_attempt(prompt.id, claim_1)  # attempt 1 ends, late
    assert await _ended_of(session_factory, prompt.id) is False
    assert await _claim_of(session_factory, prompt.id) == claim_2
    assert await _decisions(session_factory, user, conv.id, prompt.id) == (
        False,
        True,
        False,
        False,
    )

    await turn_heartbeat.end_turn_attempt(prompt.id, claim_2)  # attempt 2's own end
    assert await _decisions(session_factory, user, conv.id, prompt.id) == (True, False, True, True)


@pytest.mark.asyncio
async def test_an_old_attempts_beat_never_refreshes_the_new_claim(session_factory):
    """An older attempt still beating (it was claimed over) cannot keep the
    newer claim's stamp fresh, nor its own."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _failed_prompt(session_factory, user, conv.id, failed_ago=timedelta(minutes=9))
    async with session_factory() as s:
        *_rest, claim_1 = await load_retry_target(s, conv.id, user.id, prompt.id)
    await _set_heartbeat(
        session_factory, prompt.id, ago=timedelta(seconds=CHAT_TURN_HEARTBEAT_STALE_SECONDS + 5)
    )
    async with session_factory() as s:
        *_rest, claim_2 = await load_retry_target(s, conv.id, user.id, prompt.id)
    # Attempt 2 stalls too; attempt 1 (still alive) beats.
    await _set_heartbeat(
        session_factory, prompt.id, ago=timedelta(seconds=CHAT_TURN_HEARTBEAT_STALE_SECONDS + 5)
    )
    stale = await _heartbeat_of(session_factory, prompt.id)
    await turn_heartbeat.touch_turn_heartbeat(prompt.id, claim_1)
    assert await _heartbeat_of(session_factory, prompt.id) == stale
    # Attempt 2's own beat does refresh it.
    await turn_heartbeat.touch_turn_heartbeat(prompt.id, claim_2)
    assert await _heartbeat_of(session_factory, prompt.id) > stale
