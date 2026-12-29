"""Detached chat turns: a turn belongs to the turn
runner, not to the socket that sent the prompt.

Covers, on committed sessions and the real ``_process_turn`` run by the real
``InProcessTurnRunner``: a socket closing mid-turn still leaves the saved
answer; a second socket that attaches receives the live frames; Stop at each
point (writing, between tool calls, queued); the per-call checkpoint and
Continue after a turn that died; both capacity caps with queueing and
start-on-free; the explicit turn status on the prompt; and that no pooled
connection is held while a model or a tool call is waited on.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from functools import partial
from unittest.mock import patch

import pytest
import pytest_asyncio
import sqlalchemy as sa
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.agents.llm import _text_chunk_cb
from backend.agents.resume import ResumeState, turn_gathered
from backend.agents.supervisor import SupervisorResult
from backend.constants import CALL_STOPPED_RESULT
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import Message
from backend.environments.context import turn_daemons_restarted
from backend.services import builtin_tools as builtin_tools_svc
from backend.services._conversations_crypto import decrypt_message_content
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import ask_never, attach_server, conversation_selecting
from backend.tests.fixtures.waits import (  # noqa: F401 - re-exported to the files that import them from here
    idle,
    until,
    until_async,
)
from backend.tests.integration.conftest import clean_committed_world
from backend.tests.integration.test_failed_turn_persistence import (
    _drain_background_tasks,
    _fetch_messages,
    _get_conversation_detail,
    _make_conversation,
    _make_user,
    _patched_supervisor,
)
from backend.tests.integration.test_repeat_call_guard import _READ, _WRITE, _world
from backend.turns import (
    InProcessTurnRunner,
    TurnAddress,
    TurnContext,
    TurnRequest,
    set_turn_runner,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
PROMPT = "please do the thing"

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture(autouse=True)
async def _truncate_after():
    """These tests commit their world (the turn must own real connections);
    each test starts from a clean slate again.

    The fire-and-forget audit/trace writes
    of a turn are awaited FIRST - one still holding a lock on a row of the tables
    truncated below used to hang the truncate (and with it the suite) forever -
    and the truncate itself runs with a ``lock_timeout``, so a lock nobody
    releases fails the test instead of hanging the run."""
    yield
    await clean_committed_world()


@pytest_asyncio.fixture
async def runner():
    r = InProcessTurnRunner(8)
    set_turn_runner(r)
    yield r
    # A failing test must not leave a turn holding connections (the slate is
    # truncated after it).
    await r.shutdown(0.2)
    set_turn_runner(None)


class Viewer:
    """A socket as the runner sees it: records frames; ``dead`` makes it fail."""

    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.dead = False

    async def send(self, frame: dict) -> None:
        if self.dead:
            raise RuntimeError("Cannot call 'send' once a close message has been sent")
        self.frames.append(frame)

    def of_type(self, frame_type: str) -> list[dict]:
        return [f for f in self.frames if f.get("type") == frame_type]


def turn_body(maker, user, frame: dict):
    """The body ``_run_turn`` hands the runner in the endpoint, minus auth."""
    from backend.api import chat as chat_module

    async def _body(ctx: TurnContext) -> None:
        async with maker() as db:
            await chat_module._process_turn(ctx.sink, user, db, frame, None, ctx=ctx)

    return _body


def start(runner, maker, user, conv_id, viewer, frame=None) -> None:
    frame = frame if frame is not None else {"message": PROMPT, "conversation_id": str(conv_id)}
    runner.start(
        TurnRequest(
            user_id=user.id,
            conversation_id=conv_id,
            origin=viewer,
            body=turn_body(maker, user, frame),
        )
    )


async def finish(runner) -> None:
    """Let every turn end, then the fire-and-forget writes land."""
    await idle(runner)
    await drain_pending_writes()
    await _drain_background_tasks()


async def prompt_row(maker, conv_id) -> Message:
    async with maker() as s:
        return (
            (
                await s.execute(
                    select(Message)
                    .where(Message.conversation_id == conv_id, Message.role == "user")
                    .order_by(Message.sequence.desc())
                )
            )
            .scalars()
            .first()
        )


async def plain(maker, user_id, message: Message) -> str:
    async with maker() as s:
        return await decrypt_message_content(s, message.content, user_id)


async def stored_state(maker, user_id, raw: bytes | None) -> ResumeState | None:
    if raw is None:
        return None
    async with maker() as s:
        return ResumeState.loads(await decrypt_message_content(s, raw, user_id))


async def two_convs(maker):
    user = await _make_user(maker)
    return user, await _make_conversation(maker, user.id), await _make_conversation(maker, user.id)


# --- a disconnect never cancels the turn -------------------------------------------------


@pytest.mark.asyncio
async def test_closing_the_socket_mid_turn_still_saves_the_answer(session_factory, runner):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    release = asyncio.Event()

    async def supervisor(**kwargs):
        await release.wait()
        return SupervisorResult(response="the answer nobody was watching", persona_name="p")

    viewer = Viewer()
    with _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, viewer)
        await until(lambda: runner.snapshot(user.id, conv.id).status == "running")
        # The tab closes: the socket dies, the endpoint unsubscribes it.
        viewer.dead = True
        runner.unsubscribe(viewer)
        release.set()
        await finish(runner)

    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert await plain(session_factory, user.id, msgs[1]) == "the answer nobody was watching"
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_status == "ended" and prompt.heartbeat_ended is True
    # The reload shows the answer, no running turn.
    detail = await _get_conversation_detail(user, conv.id)
    assert detail.active_turn is None
    assert detail.messages[-1].content == "the answer nobody was watching"


@pytest.mark.asyncio
async def test_an_error_is_saved_with_no_viewer_too(session_factory, runner):
    from backend.agents.llm import LLMTransientError

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    release = asyncio.Event()

    async def supervisor(**kwargs):
        await release.wait()
        raise LLMTransientError("gpt-x", status_code=503, attempts=2)

    viewer = Viewer()
    with _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, viewer)
        await until(lambda: runner.snapshot(user.id, conv.id).status == "running")
        viewer.dead = True
        runner.unsubscribe(viewer)
        release.set()
        await finish(runner)

    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"]
    detail = await _get_conversation_detail(user, conv.id)
    assert detail.messages[-1].is_error is True
    assert detail.messages[-2].retry.allowed is True


# --- a second socket attaches and receives the live frames -------------------------------


@pytest.mark.asyncio
async def test_a_second_socket_that_attaches_receives_the_live_frames(session_factory, runner):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    first_chunk_sent = asyncio.Event()
    attached = asyncio.Event()

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()("Hello ")
        first_chunk_sent.set()
        await attached.wait()
        await _text_chunk_cb.get()("world")
        return SupervisorResult(response="Hello world", persona_name="p")

    origin, second = Viewer(), Viewer()
    with _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, origin)
        await first_chunk_sent.wait()
        # Text chunks are coalesced on the bus: let the first one go out before the
        # second socket attaches, or it would be part of the same notification.
        await until(lambda: [f["content"] for f in origin.of_type("text_chunk")] == ["Hello "])
        snapshot = await runner.watch(user.id, conv.id, second)
        # It learns the state of the turn (no text written so far is kept: it
        # follows the frames from here and the answer arrives whole).
        assert snapshot.status == "running"
        assert snapshot.turn_id is not None
        attached.set()
        await finish(runner)

    chunks = [f["content"] for f in second.of_type("text_chunk")]
    assert chunks == ["world"]
    [response] = second.of_type("response")
    assert response["content"] == "Hello world"
    assert [f["content"] for f in origin.of_type("text_chunk")] == ["Hello ", "world"]
    # The turn's end reaches the watcher as an idle state.
    assert second.of_type("turn_state")[-1]["status"] == "idle"


# --- Stop ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_while_writing_saves_the_partial_text_as_a_stopped_answer(
    session_factory, runner
):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    wrote = asyncio.Event()

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()("The first half of ")
        await _text_chunk_cb.get()("the answer")
        wrote.set()
        await asyncio.sleep(60)

    viewer = Viewer()
    with _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, viewer)
        await wrote.wait()
        assert await runner.stop(TurnAddress(conv.id), requested_by=user.id) is True
        await finish(runner)

    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert await plain(session_factory, user.id, msgs[1]) == "The first half of the answer"
    assert (msgs[1].cut_off, msgs[1].cut_off_reason) == (True, "stopped")
    [response] = viewer.of_type("response")
    assert response["cut_off"] is True and response["cut_off_reason"] == "stopped"
    assert response["message_id"] == str(msgs[1].id)
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_status == "ended" and prompt.heartbeat_ended is True
    # An audit row and a `turn_stopped` trace row record the stop.
    async with session_factory() as s:
        trace = (
            await s.execute(
                text(
                    "SELECT payload FROM audit_trace_events WHERE audit_event_id = :a "
                    "AND event_type = 'turn_stopped'"
                ),
                {"a": msgs[1].audit_event_id},
            )
        ).all()
        audit = (
            await s.execute(
                text("SELECT status FROM audit_tool_calls WHERE id = :a"),
                {"a": msgs[1].audit_event_id},
            )
        ).all()
    assert [t[0]["phase"] for t in trace] == ["writing"]
    assert audit == [("success",)]
    # The read API: Retry is offered (the answer is cut off), as a stopped answer.
    detail = await _get_conversation_detail(user, conv.id)
    assert detail.messages[-1].cut_off_reason == "stopped"
    assert detail.messages[-2].retry.allowed is True


@pytest.mark.asyncio
async def test_a_stopped_answer_keeps_the_compacted_note(session_factory, runner):
    """A run that compacted tool results and was then stopped while
    writing stores the flag on the stopped answer and sends it on its frame."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    wrote = asyncio.Event()

    async def supervisor(**kwargs):
        turn_gathered.get().tool_results_compacted = True
        await _text_chunk_cb.get()("Half an answer")
        wrote.set()
        await asyncio.sleep(60)

    viewer = Viewer()
    with _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, viewer)
        await wrote.wait()
        assert await runner.stop(TurnAddress(conv.id), requested_by=user.id) is True
        await finish(runner)

    msgs = await _fetch_messages(session_factory, conv.id)
    assert msgs[1].cut_off_reason == "stopped"
    assert msgs[1].tool_results_compacted is True
    [response] = viewer.of_type("response")
    assert response["tool_results_compacted"] is True
    detail = await _get_conversation_detail(user, conv.id)
    assert detail.messages[-1].tool_results_compacted is True


@pytest.mark.asyncio
async def test_a_stopped_answer_can_be_continued(session_factory, runner):
    from backend.agents.groups.base import ContinuedAnswer
    from backend.api import chat as chat_module
    from backend.tests.integration.test_failed_turn_persistence import FakeWebSocket

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    wrote = asyncio.Event()

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()("Half an answer")
        wrote.set()
        await asyncio.sleep(60)

    with _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, Viewer())
        await wrote.wait()
        await runner.stop(TurnAddress(conv.id), requested_by=user.id)
        await finish(runner)
    stopped = (await _fetch_messages(session_factory, conv.id))[1]

    async def continue_answer(self, **kwargs):
        await _text_chunk_cb.get()(" and the rest.")
        return ContinuedAnswer(
            text=" and the rest.", cut_off=None, persona_name="p", next_sequence=1
        )

    ws = FakeWebSocket()
    with (
        patch(
            "backend.api.chat.PersonaSubagent.continue_answer",
            continue_answer,
        ),
        patch(
            "backend.api.chat.answer_routing_payload",
            side_effect=lambda db, m: None,
        ),
    ):
        # A stopped answer has no routing row here (the supervisor was scripted);
        # the Continue runs as the conversation's first live persona.
        from backend.tests.fixtures.persona_access import make_persona  # noqa: F401

        async with session_factory() as db:
            await chat_module._process_turn(
                ws,
                user,
                db,
                {"message": "", "conversation_id": str(conv.id), "continue_of": str(stopped.id)},
            )
    # Without a live persona selection the Continue is refused cleanly - the
    # point here is that a `stopped` answer is not refused as "not cut off".
    codes = [f["code"] for f in ws.frames_of_type("error")]
    assert "continue_not_allowed" not in codes


@pytest.mark.asyncio
async def test_stop_between_tool_calls_ends_with_the_checkpoint_and_continue(
    session_factory, runner
):
    async with session_factory() as s:
        w, persona = await _world(s, {"list_items": _READ, "move": _WRITE, "get_balance": _READ})
        await ask_never(s)
        conv = await conversation_selecting(s, w.user.id, persona.id)
        await s.commit()
        user = w.user

    in_move = asyncio.Event()
    dispatched: list[str] = []

    async def mcp(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append(tool_name)
        if tool_name == "move":
            in_move.set()
            await asyncio.sleep(60)  # the call in flight when Stop is pressed
        return {"tool": tool_name, "ok": True}

    seen: list[list[ModelMessage]] = []

    def model(script: list[tuple[str, dict]], answer: str) -> FunctionModel:
        n = [0]

        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content=answer)])
            seen.append(list(messages))
            i = n[0]
            n[0] += 1
            if i < len(script):
                name, args = script[i]
                return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)])
            return ModelResponse(parts=[TextPart(content=answer)])

        return FunctionModel(fn)

    def patches(m):
        async def _resolve(model_id, _db):
            return m

        return (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp),
        )

    viewer = Viewer()
    p1, p2 = patches(model([("list_items", {}), ("move", {"amount": 5})], "never"))
    with p1, p2:
        start(runner, session_factory, user, conv.id, viewer)
        await in_move.wait()
        # The checkpoint written before the dispatch holds the finished call and the in-flight one.
        prompt = await prompt_row(session_factory, conv.id)
        mid = await stored_state(session_factory, user.id, prompt.turn_checkpoint)
        assert [c.tool_name for c in mid.calls] == ["list_items", "move"]
        assert prompt.turn_status == "running"
        assert await runner.stop(TurnAddress(conv.id), requested_by=user.id) is True
        await finish(runner)

    [error] = viewer.of_type("error")
    assert error["code"] == "stopped" and error["retryable"] is True
    assert error["can_continue"] is True
    msgs = await _fetch_messages(session_factory, conv.id)
    prompt, reply = msgs
    state = await stored_state(session_factory, user.id, reply.resume_state)
    assert [c.tool_name for c in state.calls] == ["list_items", "move"]
    # The call in flight is kept with an "unknown result" - never sent again.
    assert CALL_STOPPED_RESULT in str(state.calls[1].result)
    assert state.calls[1].result["isError"] is True
    # The prompt's checkpoint was folded into the error reply and cleared.
    assert (await prompt_row(session_factory, conv.id)).turn_checkpoint is None
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry.allowed is True and retry.can_continue is True
    assert retry.last_error_code == "stopped"

    # Continue (resume_of): the stopped call is not dispatched again.
    resumed = Viewer()
    p1, p2 = patches(model([("get_balance", {"id": 1})], "All done."))
    with p1, p2:
        start(
            runner,
            session_factory,
            user,
            conv.id,
            resumed,
            {"message": "", "conversation_id": str(conv.id), "resume_of": str(prompt.id)},
        )
        await until(lambda: resumed.of_type("response") != [])
        await finish(runner)
    assert dispatched == ["list_items", "move", "get_balance"]
    assert resumed.of_type("response")[0]["content"] == "All done."
    first_request = seen[-2]
    returns = [
        str(p.content) for m in first_request for p in m.parts if isinstance(p, ToolReturnPart)
    ]
    assert any(CALL_STOPPED_RESULT in r for r in returns)


@pytest.mark.asyncio
async def test_stop_while_queued_leaves_the_queue_with_retry_only(session_factory):
    runner = InProcessTurnRunner(1)
    set_turn_runner(runner)
    try:
        user, conv_a, conv_b = await two_convs(session_factory)
        release = asyncio.Event()

        async def supervisor(**kwargs):
            await release.wait()
            return SupervisorResult(response="a done", persona_name="p")

        va, vb = Viewer(), Viewer()
        with _patched_supervisor(supervisor):
            start(runner, session_factory, user, conv_a.id, va)
            await until(lambda: runner.snapshot(user.id, conv_a.id).status == "running")
            start(runner, session_factory, user, conv_b.id, vb)
            await until(lambda: runner.queued_count == 1)
            assert runner.snapshot(user.id, conv_b.id).wait_reason == "capacity"
            # The prompt of the queued turn is stored, `queued`.
            await until_async(partial(_status_is, session_factory, conv_b.id, "queued"))
            detail = await _get_conversation_detail(user, conv_b.id)
            assert detail.active_turn.status == "queued"
            assert detail.active_turn.wait_reason == "capacity"
            # Not a chained step: the first persona's.
            assert detail.active_turn.chain_step == 0
            assert [s["status"] for s in vb.of_type("turn_state")][-1] == "queued"

            assert await runner.stop(TurnAddress(conv_b.id), requested_by=user.id) is True
            await until(lambda: runner.snapshot(user.id, conv_b.id).status == "idle")
            release.set()
            await finish(runner)

        msgs_b = await _fetch_messages(session_factory, conv_b.id)
        assert [m.role for m in msgs_b] == ["user", "assistant"]
        [error] = vb.of_type("error")
        assert error["code"] == "stopped" and not error.get("can_continue")
        assert (await prompt_row(session_factory, conv_b.id)).turn_status == "ended"
        detail = await _get_conversation_detail(user, conv_b.id)
        retry = [m for m in detail.messages if m.role == "user"][-1].retry
        assert retry.allowed is True and retry.can_continue is False
        assert retry.last_error_code == "stopped"
        # Nothing ran for it: the supervisor was called once, for A.
        assert [m.role for m in await _fetch_messages(session_factory, conv_a.id)] == [
            "user",
            "assistant",
        ]
    finally:
        await runner.shutdown(0.2)
        set_turn_runner(None)


async def _status_is(maker, conv_id, status: str) -> bool:
    row = await prompt_row(maker, conv_id)
    return row is not None and row.turn_status == status


# --- capacity ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_process_slot_cap_queues_and_starts_in_order(session_factory):
    runner = InProcessTurnRunner(1)
    set_turn_runner(runner)
    try:
        user, conv_a, conv_b = await two_convs(session_factory)
        gates = {conv_a.id: asyncio.Event(), conv_b.id: asyncio.Event()}
        order: list[uuid.UUID] = []

        async def supervisor(**kwargs):
            conv_id = kwargs["conversation_id"]
            order.append(conv_id)
            await gates[conv_id].wait()
            return SupervisorResult(response="ok", persona_name="p")

        va, vb = Viewer(), Viewer()
        with _patched_supervisor(supervisor):
            start(runner, session_factory, user, conv_a.id, va)
            await until(lambda: runner.snapshot(user.id, conv_a.id).status == "running")
            start(runner, session_factory, user, conv_b.id, vb)
            await until(lambda: runner.queued_count == 1)
            assert (runner.running_count, runner.queued_count) == (1, 1)
            assert order == [conv_a.id]
            # B starts, by itself, the moment A's slot frees.
            gates[conv_a.id].set()
            await until(lambda: runner.snapshot(user.id, conv_b.id).status == "running")
            # (Frames travel over the bus: a moment after the state changed.)
            await until(
                lambda: [f["status"] for f in vb.of_type("turn_state")][:2] == ["queued", "running"]
            )
            await until_async(partial(_status_is, session_factory, conv_b.id, "running"))
            gates[conv_b.id].set()
            await finish(runner)
        assert order == [conv_a.id, conv_b.id]
        assert runner.running_count == 0
    finally:
        await runner.shutdown(0.2)
        set_turn_runner(None)


@pytest.mark.asyncio
async def test_the_per_user_limit_queues_a_users_extra_turn_but_not_another_users(
    session_factory,
):
    runner = InProcessTurnRunner(8)
    set_turn_runner(runner)
    try:
        user, conv_a, conv_b = await two_convs(session_factory)
        other = await _make_user(session_factory)
        conv_o = await _make_conversation(session_factory, other.id)
        gates = {c.id: asyncio.Event() for c in (conv_a, conv_b, conv_o)}

        async def supervisor(**kwargs):
            await gates[kwargs["conversation_id"]].wait()
            return SupervisorResult(response="ok", persona_name="p")

        async def one(**_kw):
            return 1

        va, vb, vo = Viewer(), Viewer(), Viewer()
        with (
            _patched_supervisor(supervisor),
            patch("backend.api.chat.get_user_running_turns_limit", one),
        ):
            start(runner, session_factory, user, conv_a.id, va)
            await until(lambda: runner.snapshot(user.id, conv_a.id).status == "running")
            start(runner, session_factory, user, conv_b.id, vb)
            start(runner, session_factory, other, conv_o.id, vo)
            await until(lambda: runner.queued_count == 1)
            await until(lambda: runner.snapshot(other.id, conv_o.id).status == "running")
            assert runner.snapshot(user.id, conv_b.id).wait_reason == "user_limit"
            assert runner.running_for(user.id) == 1
            gates[conv_a.id].set()
            await until(lambda: runner.snapshot(user.id, conv_b.id).status == "running")
            for g in gates.values():
                g.set()
            await finish(runner)
    finally:
        await runner.shutdown(0.2)
        set_turn_runner(None)


@pytest.mark.asyncio
async def test_a_second_prompt_for_a_conversation_with_a_turn_is_refused(session_factory, runner):
    from backend.turns import TurnInProgressError

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    release = asyncio.Event()

    async def supervisor(**kwargs):
        await release.wait()
        return SupervisorResult(response="ok", persona_name="p")

    with _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, Viewer())
        with pytest.raises(TurnInProgressError):
            start(runner, session_factory, user, conv.id, Viewer())
        release.set()
        await finish(runner)


# --- the per-call checkpoint ------------------------------------------------


@pytest.mark.asyncio
async def test_the_checkpoint_follows_every_call_and_is_cleared_with_the_answer(
    session_factory, runner
):
    async with session_factory() as s:
        w, persona = await _world(s, {"list_items": _READ, "get_balance": _READ})
        conv = await conversation_selecting(s, w.user.id, persona.id)
        await s.commit()
        user = w.user

    observed: list[list[str]] = []

    async def mcp(base_url, server_name, tool_name, arguments, **kwargs):
        prompt = await prompt_row(session_factory, conv.id)
        state = await stored_state(session_factory, user.id, prompt.turn_checkpoint)
        observed.append([c.tool_name for c in state.calls] if state else [])
        return {"tool": tool_name, "ok": True}

    script = [("list_items", {}), ("get_balance", {"id": 1})]
    n = [0]

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if not info.function_tools:
            return ModelResponse(parts=[TextPart(content="final")])
        i = n[0]
        n[0] += 1
        if i < len(script):
            return ModelResponse(parts=[ToolCallPart(tool_name=script[i][0], args=script[i][1])])
        return ModelResponse(parts=[TextPart(content="final")])

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp),
    ):
        start(runner, session_factory, user, conv.id, Viewer())
        await finish(runner)

    # While call 1 was in flight its own entry was already checkpointed; while
    # call 2 was, call 1 was finished and call 2 recorded.
    assert observed == [["list_items"], ["list_items", "get_balance"]]
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_checkpoint is None and prompt.turn_status == "ended"


@pytest.mark.asyncio
async def test_a_turn_that_died_offers_continue_from_its_checkpoint(session_factory, runner):
    async with session_factory() as s:
        w, persona = await _world(s, {"list_items": _READ, "move": _WRITE})
        await ask_never(s)
        conv = await conversation_selecting(s, w.user.id, persona.id)
        await s.commit()
        user = w.user

    in_move = asyncio.Event()
    dispatched: list[str] = []

    async def mcp(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append(tool_name)
        if tool_name == "move":
            in_move.set()
            await asyncio.sleep(60)
        return {"tool": tool_name, "ok": True}

    script = [("list_items", {}), ("move", {"amount": 1})]
    n = [0]
    seen: list[list[ModelMessage]] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if not info.function_tools:
            return ModelResponse(parts=[TextPart(content="final")])
        seen.append(list(messages))
        i = n[0]
        n[0] += 1
        if i < len(script) and len(seen) <= 2:
            return ModelResponse(parts=[ToolCallPart(tool_name=script[i][0], args=script[i][1])])
        return ModelResponse(parts=[TextPart(content="Recovered.")])

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp),
    ):
        start(runner, session_factory, user, conv.id, Viewer())
        await in_move.wait()
        # The process dies: no end write, no reply. (Abandoned task, heartbeat gone.)
        task = next(iter(runner._turns)).task
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await drain_pending_writes()

    # A shutdown-cancel ends the attempt but keeps the checkpoint ...
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_checkpoint is not None
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry.allowed is True and retry.can_continue is True

    # ... and a hard crash (nothing ended it) offers Continue once the heartbeat is stale.
    from backend.constants import CHAT_TURN_HEARTBEAT_STALE_SECONDS

    async with session_factory() as s:
        await s.execute(
            sa.update(Message)
            .where(Message.id == prompt.id)
            .values(
                heartbeat_ended=False,
                turn_status="running",
                heartbeat_at=sa.func.clock_timestamp()
                - sa.text(f"interval '{CHAT_TURN_HEARTBEAT_STALE_SECONDS + 60} seconds'"),
            )
        )
        await s.commit()
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    # (The read itself ends the dead attempt - its heartbeat is past the dead-after
    # bound - keeping the checkpoint.)
    assert retry.running is False and retry.turn_status == "ended"
    assert retry.allowed is True and retry.can_continue is True

    # Continue: the call in flight at death is told as lost, never sent again.
    n[0] = 99
    resumed = Viewer()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp),
    ):
        start(
            runner,
            session_factory,
            user,
            conv.id,
            resumed,
            {"message": "", "conversation_id": str(conv.id), "resume_of": str(prompt.id)},
        )
        await finish(runner)
    assert dispatched == ["list_items", "move"]
    assert resumed.of_type("response")[0]["content"] == "Recovered."
    returns = [str(p.content) for m in seen[-1] for p in m.parts if isinstance(p, ToolReturnPart)]
    assert any("server restarted during this call" in r for r in returns)
    assert (await prompt_row(session_factory, conv.id)).turn_checkpoint is None


# --- no connection is held while a model or a tool call is waited on --------


class _Checkouts:
    """Live pool checkouts of one engine (the turn's)."""

    def __init__(self, engine) -> None:
        self.live = 0
        self.seen: list[tuple[str, int]] = []
        sa.event.listen(engine.sync_engine, "checkout", self._out)
        sa.event.listen(engine.sync_engine, "checkin", self._in)

    def _out(self, *_a) -> None:
        self.live += 1

    def _in(self, *_a) -> None:
        self.live -= 1


@pytest.mark.asyncio
async def test_no_pooled_connection_is_held_during_a_model_or_a_tool_call(runner):
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    observer = create_async_engine(ASYNC_URL, poolclass=NullPool)
    checkouts = _Checkouts(engine)
    try:
        async with maker() as s:
            w, persona = await _world(
                s, {"list_items": _READ, "move": _WRITE, "get_balance": _READ}
            )
            await ask_never(s)
            # A built-in tool (none committing of its own) runs in-process ON the turn's
            # session: the guards read, and
            # leaves its transaction open - only the release after the tool returns
            # (`_release_connection_after`) hands the connection back before the
            # model's next request.
            builtin = await builtin_tools_svc.ensure_builtin_server(s)
            await attach_server(s, persona.id, builtin.id, ["suggest_next_prompt"])
            conv = await conversation_selecting(s, w.user.id, persona.id)
            await s.commit()
            user = w.user

        async def idle_in_transaction() -> int:
            async with observer.connect() as conn:
                return (
                    await conn.execute(
                        text(
                            "SELECT count(*) FROM pg_stat_activity WHERE datname = "
                            "current_database() AND state = 'idle in transaction' "
                            "AND pid <> pg_backend_pid()"
                        )
                    )
                ).scalar_one()

        violations: list[str] = []

        async def check(where: str) -> None:
            # Fire-and-forget audit/trace writes run on connections of their own;
            # let them land so only a connection held across the wait is counted.
            await drain_pending_writes()
            checkouts.seen.append((where, checkouts.live))
            # Recorded, not raised: a raise inside the fake would be swallowed
            # into the turn's own error frame.
            if checkouts.live:
                violations.append(f"a pooled connection was checked out during {where}")
            if await idle_in_transaction():
                violations.append(f"a connection was idle in transaction during {where}")

        async def mcp(base_url, server_name, tool_name, arguments, **kwargs):
            await check(f"the {tool_name} tool call")
            return {"tool": tool_name, "ok": True}

        script = [
            ("list_items", {}),
            ("suggest_next_prompt", {"prompt": "Anything else?"}),
            ("move", {"amount": 1}),
            ("get_balance", {"id": 1}),
        ]
        n = [0]

        async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            await check("a model call")
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content="final")])
            i = n[0]
            n[0] += 1
            if i < len(script):
                return ModelResponse(
                    parts=[ToolCallPart(tool_name=script[i][0], args=script[i][1])]
                )
            return ModelResponse(parts=[TextPart(content="final")])

        async def _resolve(model_id, _db):
            return FunctionModel(fn)

        viewer = Viewer()
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp),
        ):
            runner.start(
                TurnRequest(
                    user_id=user.id,
                    conversation_id=conv.id,
                    origin=viewer,
                    body=turn_body(
                        maker, user, {"message": PROMPT, "conversation_id": str(conv.id)}
                    ),
                )
            )
            await idle(runner)
        await drain_pending_writes()
        await _drain_background_tasks()
        assert violations == []
        assert viewer.of_type("response"), viewer.frames
        # Three tool calls and the model calls around them were all observed.
        wheres = [w for w, _ in checkouts.seen]
        assert wheres.count("a model call") >= 5
        # The built-in tool ran no fake (it is in-process); the model call after it
        # is the one that proves the release.
        assert [w for w in wheres if w.endswith("tool call")] == [
            "the list_items tool call",
            "the move tool call",
            "the get_balance tool call",
        ]
    finally:
        await observer.dispose()
        await engine.dispose()


# --- A Stop that arrives once the run is over ---------------------------


async def audit_rows(maker, conv_id) -> list[tuple[str]]:
    async with maker() as s:
        return (
            await s.execute(
                text("SELECT status FROM audit_tool_calls WHERE conversation_id = :c"),
                {"c": conv_id},
            )
        ).all()


async def trace_phases(maker, audit_id) -> list[str]:
    async with maker() as s:
        rows = (
            await s.execute(
                text(
                    "SELECT payload FROM audit_trace_events WHERE audit_event_id = :a "
                    "AND event_type = 'turn_stopped'"
                ),
                {"a": audit_id},
            )
        ).all()
    return [r[0]["phase"] for r in rows]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [True, False], ids=["streamed", "not_streamed"])
async def test_a_stop_after_the_run_returned_is_refused_and_the_answer_is_stored_once(
    session_factory, runner, streamed
):
    """The run is over and only the answer's persistence is left: Stop no longer
    cancels (it used to store a SECOND reply - the streamed text as a stopped
    answer, or a "You stopped this turn." error after the real one)."""
    from backend.api import chat as chat_module

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    reached = asyncio.Event()
    real = chat_module.persist_assistant_message

    async def slow_persist(*args, **kwargs):
        reached.set()
        await asyncio.sleep(0.4)  # Stop lands here
        return await real(*args, **kwargs)

    async def supervisor(**kwargs):
        if streamed:
            await _text_chunk_cb.get()("The whole answer")
        return SupervisorResult(response="The whole answer", persona_name="p")

    viewer = Viewer()
    with (
        _patched_supervisor(supervisor),
        patch.object(chat_module, "persist_assistant_message", slow_persist),
    ):
        start(runner, session_factory, user, conv.id, viewer)
        await asyncio.wait_for(reached.wait(), 10)
        assert await runner.stop(TurnAddress(conv.id), requested_by=user.id) is False
        await finish(runner)

    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert await plain(session_factory, user.id, msgs[1]) == "The whole answer"
    assert (msgs[1].cut_off, msgs[1].cut_off_reason) == (False, None)
    [response] = viewer.of_type("response")
    assert response["content"] == "The whole answer" and response["cut_off"] is False
    assert viewer.of_type("error") == []
    assert await audit_rows(session_factory, conv.id) == [("success",)]
    assert await trace_phases(session_factory, msgs[1].audit_event_id) == []
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_status == "ended" and prompt.heartbeat_ended is True


@pytest.mark.asyncio
async def test_a_stop_while_the_turn_closes_down_cannot_skip_the_audit_or_the_response(
    session_factory, runner
):
    from backend.api import chat as chat_module

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    reached = asyncio.Event()
    real = chat_module.stop_turn_heartbeat

    async def slow_stop(heartbeat):
        reached.set()
        await asyncio.sleep(0.4)  # Stop lands in the finally
        await real(heartbeat)

    async def supervisor(**kwargs):
        return SupervisorResult(response="done", persona_name="p")

    viewer = Viewer()
    with (
        _patched_supervisor(supervisor),
        patch.object(chat_module, "stop_turn_heartbeat", slow_stop),
    ):
        start(runner, session_factory, user, conv.id, viewer)
        await asyncio.wait_for(reached.wait(), 10)
        assert await runner.stop(TurnAddress(conv.id), requested_by=user.id) is False
        await finish(runner)

    assert [f["content"] for f in viewer.of_type("response")] == ["done"]
    assert await audit_rows(session_factory, conv.id) == [("success",)]
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_status == "ended" and prompt.heartbeat_ended is True


@pytest.mark.asyncio
async def test_a_stop_requested_in_the_loop_turn_the_run_returns_in_is_withdrawn(
    session_factory, runner
):
    """The cancel is requested but not delivered yet when the run returns: the
    answer finished first, so it is stored normally."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    results: list[bool] = []

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()("Finished")
        results.append(await runner.stop(TurnAddress(conv.id), requested_by=user.id))
        return SupervisorResult(response="Finished", persona_name="p")

    viewer = Viewer()
    with _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, viewer)
        await finish(runner)

    assert results == [True]
    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert (msgs[1].cut_off, await plain(session_factory, user.id, msgs[1])) == (False, "Finished")
    assert [f["content"] for f in viewer.of_type("response")] == ["Finished"]
    assert viewer.of_type("error") == []


@pytest.mark.asyncio
async def test_a_stop_during_the_end_of_a_continue_keeps_the_stored_continuation(
    session_factory, runner
):
    from backend.agents.groups.base import ContinuedAnswer
    from backend.api import chat as chat_module

    async with session_factory() as s:
        w, persona = await _world(s, {"list_items": _READ})
        conv = await conversation_selecting(s, w.user.id, persona.id)
        await s.commit()
        user = w.user

    wrote = asyncio.Event()

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()("Half an answer")
        wrote.set()
        await asyncio.sleep(60)

    with _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, Viewer())
        await wrote.wait()
        await runner.stop(TurnAddress(conv.id), requested_by=user.id)
        await finish(runner)
    stopped = (await _fetch_messages(session_factory, conv.id))[1]

    reached = asyncio.Event()
    real = chat_module.append_to_assistant_message

    async def slow_append(*args, **kwargs):
        reached.set()
        await asyncio.sleep(0.4)  # Stop lands here
        return await real(*args, **kwargs)

    async def continue_answer(self, **kwargs):
        await _text_chunk_cb.get()(" and the rest.")
        return ContinuedAnswer(
            text=" and the rest.", cut_off=None, persona_name="p", next_sequence=1
        )

    viewer = Viewer()
    frame = {"message": "", "conversation_id": str(conv.id), "continue_of": str(stopped.id)}
    with (
        patch("backend.api.chat.PersonaSubagent.continue_answer", continue_answer),
        patch.object(chat_module, "append_to_assistant_message", slow_append),
    ):
        start(runner, session_factory, user, conv.id, viewer, frame)
        await asyncio.wait_for(reached.wait(), 10)
        assert await runner.stop(TurnAddress(conv.id), requested_by=user.id) is False
        await finish(runner)

    assert viewer.of_type("error") == []
    [response] = viewer.of_type("response")
    assert response["content"] == "Half an answer and the rest."
    assert response["cut_off"] is False
    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert await plain(session_factory, user.id, msgs[1]) == "Half an answer and the rest."


@pytest.mark.asyncio
async def test_a_stop_after_a_tool_round_preamble_is_a_stop_between_calls(session_factory, runner):
    """A long preamble streamed before a tool call is that round's text, not the
    answer: a Stop before the call's dispatch checkpoint ends the turn like a
    stop between calls, and keeps no "stopped answer"."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    in_round = asyncio.Event()

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()("Let me look that up for you, one moment while I do. " * 4)
        # The model's response started its tool call (what FinalTextStreamer reports).
        turn_gathered.get().tool_round_cb()
        in_round.set()
        await asyncio.sleep(60)

    viewer = Viewer()
    with _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, viewer)
        await asyncio.wait_for(in_round.wait(), 10)
        assert await runner.stop(TurnAddress(conv.id), requested_by=user.id) is True
        await finish(runner)

    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert (msgs[1].cut_off, msgs[1].cut_off_reason) == (False, None)
    assert await plain(session_factory, user.id, msgs[1]) == "You stopped this turn."
    assert [f["code"] for f in viewer.of_type("error")] == ["stopped"]
    assert viewer.of_type("response") == []
    assert await trace_phases(session_factory, msgs[1].audit_event_id) == ["tools"]
    # The server says it was a stop, for a reload.
    detail = await _get_conversation_detail(user, conv.id)
    assert detail.messages[-2].retry.last_error_code == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize("restarted", [True, False])
async def test_a_stop_says_whether_it_restarted_the_workspaces_background_processes(
    session_factory, runner, restarted
):
    """The dispatch notes (``turn_daemons_restarted``) that the stopped call ran in a sandbox
    with background processes: the error frame and a reload's retry info carry it, and a stop
    that reached none says nothing."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    in_call = asyncio.Event()

    async def supervisor(**kwargs):
        if restarted:
            turn_daemons_restarted.get()[0] = True
        in_call.set()
        await asyncio.sleep(60)

    viewer = Viewer()
    with _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, viewer)
        await asyncio.wait_for(in_call.wait(), 10)
        assert await runner.stop(TurnAddress(conv.id), requested_by=user.id) is True
        await finish(runner)

    [error] = viewer.of_type("error")
    assert error["code"] == "stopped"
    assert error.get("workspace_daemons_restarted", False) is restarted
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry.workspace_daemons_restarted is restarted
