# ruff: noqa: F811 - the shared fixtures are imported from test_detached_turns by name
"""Paused chat turns: pauses that hold no task.

The real ``_process_turn`` (real Supervisor, PersonaSubagent and tool loop over
pydantic-ai ``FunctionModel``s, only the MCP dispatch and model resolution
patched), run by the real ``InProcessTurnRunner``. A turn that reaches the soft
tool-call limit, or needs a desktop that is not connected, STORES its state and
ENDS its task; whoever answers it starts a new attempt of the same prompt.
Covered: the pause frees the slot and the per-user count and holds no task;
Continue resumes without re-dispatching earlier calls and never asks twice
(the hard limit still applies); Stop here answers from what was gathered; the
pause survives a runner restart; two answers (the first wins) and another
user's (refused); the desktop: pause, resume on ``relay_announce``'s
resumption, and a desktop that drops mid-call; Stop and a new prompt on a
paused turn; a paused turn is never "dead"; the read API after a restart.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from unittest.mock import patch

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from sqlalchemy import select, update

from backend.api.chat_pauses import (
    answer_paused_question,
    paused_frames,
    resume_desktop_paused_turns,
    resume_if_desktop_arrived,
    stop_paused_turn,
    stop_paused_turn_for_new_prompt,
    stop_queued_turn,
)
from backend.api.relay_registry import RelayConnection, relay_registry
from backend.api.ws_router import PendingReplyRegistry
from backend.constants import CALL_DESKTOP_LOST_RESULT
from backend.db.models.configuration import LocalMcpServer, McpServer
from backend.db.models.conversations import Message
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.services._conversations_persistence import (
    RetryNotAllowed,
    load_retry_target,
    retry_eligibility,
)
from backend.services.actor import Actor
from backend.tests.fixtures.chat_queue import intake, run_queued
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    conversation_selecting,
    make_persona,
)
from backend.tests.fixtures.waits import idle, wait_until
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    PROMPT,
    Viewer,
    _truncate_after,
    finish,
    prompt_row,
    runner,
    session_factory,
    stored_state,
    turn_body,
    until,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _fetch_messages,
    _get_conversation_detail,
    _make_user,
)
from backend.tests.integration.test_persona_routing import _make_model, _make_provider
from backend.tests.integration.test_persona_routing import _make_user as _make_user_in
from backend.tests.integration.test_repeat_call_guard import _READ, _world
from backend.turns import InProcessTurnRunner, TurnAddress, TurnRequest, set_turn_runner

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


def streamed(fn):
    """A ``FunctionModel`` for *fn* that also streams (the final answer does):
    the same decision, delivered as stream deltas."""

    async def stream(messages: list[ModelMessage], info: AgentInfo):
        response = fn(messages, info)
        for part in response.parts:
            if isinstance(part, TextPart):
                yield part.content
            elif isinstance(part, ToolCallPart):
                yield {0: DeltaToolCall(name=part.tool_name, json_args=json.dumps(part.args))}

    return FunctionModel(fn, stream_function=stream)


SUMMARY = "Summary from what was gathered."
DONE = "All done."


class Loop:
    """A model that calls ``get_balance`` with fresh arguments on every
    request of its tool loop (``calls`` times, then answers ``DONE``); its
    tools-free call answers ``SUMMARY``. Records what each loop request saw."""

    def __init__(self, calls: int = 100) -> None:
        self.calls = calls
        self.n = 0
        self.returns_seen: list[int] = []
        self.tools_free_calls = 0
        self.tool_return_texts: list[str] = []

    def model(self) -> FunctionModel:
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                self.tools_free_calls += 1
                return ModelResponse(parts=[TextPart(content=SUMMARY)])
            returns = [
                p
                for m in messages
                if isinstance(m, ModelRequest)
                for p in m.parts
                if isinstance(p, ToolReturnPart)
            ]
            self.returns_seen.append(len(returns))
            self.tool_return_texts = [str(p.content) for p in returns]
            n = self.n
            self.n += 1
            if n < self.calls:
                return ModelResponse(parts=[ToolCallPart(tool_name="get_balance", args={"n": n})])
            return ModelResponse(parts=[TextPart(content=DONE)])

        return streamed(fn)


class Dispatches:
    def __init__(self) -> None:
        self.args: list[int] = []

    async def call_tool(self, base_url, server_name, tool_name, arguments, **kwargs):
        self.args.append(arguments["n"])
        return {"tool": tool_name, "n": arguments["n"]}


def patched(loop: Loop, dispatches: Dispatches):
    async def _resolve(model_id, _db):
        return loop.model()

    return (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=dispatches.call_tool),
    )


async def soft_world(maker, *, soft: int = 2, hard: int | None = 5):
    async with maker() as s:
        w, persona = await _world(s, {"get_balance": _READ})
        persona.tool_call_soft_limit = soft
        persona.tool_call_hard_limit = hard
        conv = await conversation_selecting(s, w.user.id, persona.id)
        await s.commit()
        return w.user, conv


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


def reply(request_id: str, answer: bool, conv_id=None) -> dict:
    return {"type": "tool_limit_reply", "request_id": request_id, "continue": answer}


async def answer(
    runner, maker, user, request_id: str, cont: bool, viewer, *, as_user=None, wait_for_start=False
) -> bool:
    took = await answer_paused_question(
        reply(request_id, cont),
        runner=runner,
        user_id=(as_user or user).id,
        origin=viewer,
    )
    if took:
        # the answer queued the new attempt; a runner claims and runs it.
        if not wait_for_start:
            await run_queued(runner)
        else:
            # A claim that cannot start yet (the original attempt is still winding
            # down) is handed back and the pass ends, so ask again until one starts,
            # as the runner's own loop does on its wake-ups and poll.
            await wait_until(
                lambda: run_queued(runner), describe="a queued attempt to start", interval=0.05
            )
    return took


async def paused(runner, maker, user, conv, viewer, loop: Loop, dispatches: Dispatches) -> dict:
    """Run a turn to its soft-limit pause; returns the question frame."""
    p1, p2 = patched(loop, dispatches)
    with p1, p2:
        start(runner, maker, user, conv.id, viewer)
        await until(lambda: viewer.of_type("tool_limit_prompt") != [])
        await idle(runner)
    return viewer.of_type("tool_limit_prompt")[0]


async def trace_rows(maker, conv_id) -> list[tuple[str, dict]]:
    async with maker() as s:
        rows = (
            await s.execute(
                select(AgentTraceEvent.event_type, AgentTraceEvent.payload, AuditEvent.timestamp)
                .join(AuditEvent, AuditEvent.id == AgentTraceEvent.audit_event_id)
                .where(AuditEvent.conversation_id == conv_id)
                .order_by(AuditEvent.timestamp, AgentTraceEvent.sequence)
            )
        ).all()
        return [(r.event_type, r.payload) for r in rows]


# --- the soft-limit pause holds no task -----------------------------------------------------


@pytest.mark.asyncio
async def test_the_soft_limit_pause_frees_its_slot_and_the_user_count_and_holds_no_task(
    session_factory, runner
):
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    question = await paused(runner, session_factory, user, conv, viewer, loop, dispatches)

    # No task, no slot, no per-user count.
    await until(lambda: runner._turns == set())
    assert runner.running_count == 0 and runner.running_for(user.id) == 0
    assert runner.queued_count == 0
    assert dispatches.args == [0, 1]  # the soft limit asked before the third call
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_status == "paused" and prompt.turn_wait_reason == "tool_limit"
    assert prompt.heartbeat_ended is True
    # The question's numbers are in the encrypted checkpoint, never in clear.
    state = await stored_state(session_factory, user.id, prompt.turn_checkpoint)
    assert state.pause.kind == "tool_limit"
    assert (state.pause.calls_made, state.pause.soft_limit, state.pause.hard_limit) == (2, 2, 5)
    assert [c.tool_name for c in state.calls] == ["get_balance", "get_balance"]
    assert question["request_id"] == prompt.heartbeat_claim.hex
    assert (question["calls_made"], question["soft_limit"], question["hard_limit"]) == (2, 2, 5)
    assert "timeout_seconds" not in question
    assert viewer.of_type("turn_state")[-1]["status"] == "paused"
    assert viewer.of_type("turn_state")[-1]["wait_reason"] == "tool_limit"
    # The audit trail of the pausing attempt.
    await finish(runner)
    rows = await trace_rows(session_factory, conv.id)
    paused_rows = [p for t, p in rows if t == "turn_paused"]
    assert paused_rows == [
        {"reason": "tool_limit", "calls_made": 2, "soft_limit": 2, "hard_limit": 5}
    ]
    # Another of this user's turns is not held back by the paused one.
    assert runner.running_for(user.id) == 0


# --- Continue -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_continue_resumes_without_redispatching_and_never_asks_again(session_factory, runner):
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    question = await paused(runner, session_factory, user, conv, viewer, loop, dispatches)

    resumed = Viewer()
    asked_before = len(loop.returns_seen)
    p1, p2 = patched(loop, dispatches)
    with p1, p2:
        assert await answer(runner, session_factory, user, question["request_id"], True, resumed)
        await until(lambda: resumed.of_type("response") != [])
        await finish(runner)

    # The resumed attempt's FIRST model request already carries the two stored
    # results, replayed as tool returns (the model was not asked to redo them).
    assert loop.returns_seen[asked_before] == 2
    # Earlier calls are replayed, never dispatched again; the hard limit (5)
    # still ends the loop; the soft limit was not asked a second time.
    # (call 2 was refused at the pause and planned again by the model as 3)
    assert dispatches.args == [0, 1, 3, 4, 5]
    assert resumed.of_type("tool_limit_prompt") == []
    assert viewer.of_type("tool_limit_prompt") == [question]
    assert 2 in loop.returns_seen  # the resumed model saw the two stored results
    assert resumed.of_type("response")[0]["content"] == SUMMARY
    # The resumed attempt keeps the frame id the first one used.
    assert resumed.of_type("response")[0]["turn_id"] == question["turn_id"]
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_status == "ended" and prompt.turn_checkpoint is None
    rows = await trace_rows(session_factory, conv.id)
    outcomes = [p["outcome"] for t, p in rows if t == "tool_limit_paused"]
    assert outcomes == ["continue"]
    assert [t for t, _p in rows].count("turn_resumed") == 1


@pytest.mark.asyncio
async def test_a_resumed_attempt_resets_the_streamed_text_before_its_own(session_factory, runner):
    """The resumed attempt keeps the turn id but streams from offset
    0 again - a `stream_reset` (reason `resumed`) leads its frames, so a client
    that followed the first attempt never mixes the two."""
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    question = await paused(runner, session_factory, user, conv, viewer, loop, dispatches)
    assert viewer.of_type("stream_reset") == []  # a first attempt resets nothing

    resumed = Viewer()
    p1, p2 = patched(loop, dispatches)
    with p1, p2:
        assert await answer(runner, session_factory, user, question["request_id"], True, resumed)
        await until(lambda: resumed.of_type("response") != [])
        await finish(runner)
    kinds = [f["type"] for f in resumed.frames]
    [reset] = resumed.of_type("stream_reset")
    assert reset["reason"] == "resumed" and reset["turn_id"] == question["turn_id"]
    # Before any of the attempt's text and before its answer.
    first = kinds.index("stream_reset")
    assert all(k not in ("text_chunk", "response") for k in kinds[:first])
    assert first < kinds.index("response")


@pytest.mark.asyncio
async def test_a_resume_goes_through_the_queue_under_the_per_user_limit(session_factory):
    from backend.services import chat_turn
    from backend.services.chat_runners import register_runner

    user, conv = await soft_world(session_factory)
    r = InProcessTurnRunner(8)
    set_turn_runner(r)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    try:
        question = await paused(r, session_factory, user, conv, viewer, loop, dispatches)
        resumed = Viewer()
        p1, p2 = patched(loop, dispatches)
        with (
            p1,
            p2,
            patch.object(chat_turn, "get_user_running_turns_limit", return_value=1),
            patch("backend.turns.chat_runner.get_user_running_turns_limit", return_value=1),
        ):
            # A runner is alive; the user's single slot is taken by another
            # conversation's turn (a running row in the database).
            await register_runner(uuid.uuid4(), "test-runner", 8)
            other = await _limit_one(r, session_factory, user)
            assert await answer(r, session_factory, user, question["request_id"], True, resumed)
            await until(
                lambda: any(f.get("status") == "queued" for f in resumed.of_type("turn_state"))
            )
            assert [f for f in resumed.of_type("turn_state") if f["status"] == "queued"][0][
                "wait_reason"
            ] == "user_limit"
            assert (await prompt_row(session_factory, conv.id)).turn_status == "queued"
            assert r.running_count == 0  # the runner did not claim it
            await other.release()
            await run_queued(r)
            await until(lambda: resumed.of_type("response") != [])
            await finish(r)
    finally:
        await r.shutdown(0.2)
        set_turn_runner(None)


async def _second_conversation(maker, user):
    from backend.tests.integration.test_failed_turn_persistence import _make_conversation

    return await _make_conversation(maker, user.id)


def _hold_slot(gate: asyncio.Event, user):
    async def body(ctx) -> None:
        ctx.bind_conversation(ctx.conversation_id) if False else None
        await ctx.acquire_slot(1)
        await gate.wait()

    return body


# --- Stop here ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_here_answers_from_what_was_gathered_without_tools(session_factory, runner):
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    question = await paused(runner, session_factory, user, conv, viewer, loop, dispatches)

    resumed = Viewer()
    p1, p2 = patched(loop, dispatches)
    with p1, p2:
        assert await answer(runner, session_factory, user, question["request_id"], False, resumed)
        await until(lambda: resumed.of_type("response") != [])
        await finish(runner)
    assert dispatches.args == [0, 1]  # nothing more dispatched
    assert loop.tools_free_calls >= 1
    assert resumed.of_type("response")[0]["content"] == SUMMARY
    rows = await trace_rows(session_factory, conv.id)
    assert [p["outcome"] for t, p in rows if t == "tool_limit_paused"] == ["stop"]
    assert "step_limit_reached" not in [t for t, _p in rows]


# --- the pause survives a restart -----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_pause_survives_a_runner_restart_and_is_answered_afterwards(
    session_factory, runner
):
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    question = await paused(runner, session_factory, user, conv, viewer, loop, dispatches)
    await finish(runner)

    # A new process: a fresh runner knows nothing of the turn.
    fresh = InProcessTurnRunner(8)
    set_turn_runner(fresh)
    try:
        assert fresh.snapshot(user.id, conv.id).status == "idle"
        detail = await _get_conversation_detail(user, conv.id)
        assert detail.active_turn.status == "paused"
        assert detail.active_turn.wait_reason == "tool_limit"
        assert detail.active_turn.question.request_id == question["request_id"]
        assert detail.active_turn.question.calls_made == 2
        # A reattaching socket is handed the stored question again.
        from backend.services.paused_turns import read_paused_turn

        frames = paused_frames(await read_paused_turn(user.id, conv.id))
        assert [f["type"] for f in frames] == ["turn_state", "tool_limit_prompt"]
        assert frames[1] == question

        resumed = Viewer()
        p1, p2 = patched(loop, dispatches)
        with p1, p2:
            assert await answer(fresh, session_factory, user, question["request_id"], True, resumed)
            await until(lambda: resumed.of_type("response") != [])
            await finish(fresh)
        # (call 2 was refused at the pause and planned again by the model as 3)
        assert dispatches.args == [0, 1, 3, 4, 5]
    finally:
        await fresh.shutdown(0.2)
        set_turn_runner(None)


# --- two answers, and somebody else's -------------------------------------------------------


@pytest.mark.asyncio
async def test_the_first_answer_wins_and_a_second_one_starts_nothing(session_factory, runner):
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    question = await paused(runner, session_factory, user, conv, viewer, loop, dispatches)

    first, second = Viewer(), Viewer()
    p1, p2 = patched(loop, dispatches)
    with p1, p2:
        took = await asyncio.gather(
            answer(runner, session_factory, user, question["request_id"], True, first),
            answer(runner, session_factory, user, question["request_id"], False, second),
        )
        assert sorted(took) == [False, True]
        await until(
            lambda: (
                runner.running_count == 0
                and (first.of_type("response") or second.of_type("response"))
            )
        )
        await finish(runner)
    winner = first if took[0] else second
    loser = second if took[0] else first
    assert winner.of_type("response") != [] and loser.of_type("response") == []
    # One resumed attempt only: the dispatches are not doubled.
    assert len(dispatches.args) == len(set(dispatches.args))
    # A late answer after the fact is dropped too.
    assert not await answer(runner, session_factory, user, question["request_id"], True, Viewer())


@pytest.mark.asyncio
async def test_another_users_reply_answers_nothing(session_factory, runner):
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    question = await paused(runner, session_factory, user, conv, viewer, loop, dispatches)
    intruder = await _make_user(session_factory)

    resumed = Viewer()
    assert not await answer(
        runner, session_factory, user, question["request_id"], True, resumed, as_user=intruder
    )
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_status == "paused" and resumed.frames == []
    # ...nor can they stop it.
    actor = Actor(id=intruder.id, email=intruder.email, display_name="x", role="user")
    assert await stop_paused_turn(runner, actor, conv.id) is None
    assert (await prompt_row(session_factory, conv.id)).turn_status == "paused"
    # The owner still can.
    assert await answer(runner, session_factory, user, question["request_id"], False, resumed)
    p1, p2 = patched(loop, dispatches)
    with p1, p2:
        await until(lambda: resumed.of_type("response") != [])
        await finish(runner)


# --- Stop, and a new prompt, on a paused turn ----------------------------------------------


def actor_of(user) -> Actor:
    return Actor(id=user.id, email=user.email, display_name="x", role="user")


@pytest.mark.asyncio
async def test_stop_on_a_paused_turn_ends_it_as_a_stop_between_calls(session_factory, runner):
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    await paused(runner, session_factory, user, conv, viewer, loop, dispatches)
    watcher = Viewer()
    await runner.watch(user.id, conv.id, watcher)

    frames = await stop_paused_turn(runner, actor_of(user), conv.id)
    await finish(runner)
    [error, idle] = frames
    assert error["code"] == "stopped" and error["retryable"] is True
    assert error["can_continue"] is True
    # The closing frame names its conversation: a client showing another one ignores it.
    assert error["conversation_id"] == str(conv.id)
    assert idle["status"] == "idle"
    assert [f["type"] for f in watcher.frames] == ["error", "turn_state"]
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_status == "ended" and prompt.turn_checkpoint is None
    prompt, reply = await _fetch_messages(session_factory, conv.id)
    state = await stored_state(session_factory, user.id, reply.resume_state)
    assert [c.tool_name for c in state.calls] == ["get_balance", "get_balance"]
    assert state.pause is None
    detail = await _get_conversation_detail(user, conv.id)
    assert detail.active_turn is None
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry.allowed is True and retry.can_continue is True
    assert retry.last_error_code == "stopped"
    rows = await trace_rows(session_factory, conv.id)
    assert ("turn_stopped", {"phase": "paused", "calls": 2}) in rows
    # Nothing answers it any more.
    assert await stop_paused_turn(runner, actor_of(user), conv.id) is None


@pytest.mark.asyncio
async def test_a_new_prompt_on_a_paused_conversation_stops_it_then_runs(session_factory, runner):
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    await paused(runner, session_factory, user, conv, viewer, loop, dispatches)

    frame = {"message": "something else", "conversation_id": str(conv.id)}
    frames = await stop_paused_turn_for_new_prompt(runner, actor_of(user), frame)
    assert [f["type"] for f in frames] == ["error", "turn_state"]
    fresh_view = Viewer()
    quick = Loop(calls=0)
    p1, p2 = patched(quick, Dispatches())
    with p1, p2:
        start(runner, session_factory, user, conv.id, fresh_view, frame)
        await until(lambda: fresh_view.of_type("response") != [])
        await finish(runner)
    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant", "user", "assistant"]
    first_prompt = msgs[0]
    async with session_factory() as s:
        assert (await s.get(Message, first_prompt.id)).turn_status == "ended"
    # A retry / resume frame never does this.
    assert (
        await stop_paused_turn_for_new_prompt(
            runner, actor_of(user), {"conversation_id": str(conv.id), "retry_of": "x"}
        )
        == []
    )


@pytest.mark.asyncio
async def test_a_queued_or_running_turn_still_refuses_a_new_prompt(session_factory, runner):
    from backend.turns import TurnInProgressError

    user, conv = await soft_world(session_factory)
    gate = asyncio.Event()
    runner.start(
        TurnRequest(
            user_id=user.id,
            conversation_id=conv.id,
            origin=Viewer(),
            body=_hold_slot_for(conv.id, gate),
        )
    )
    with pytest.raises(TurnInProgressError):
        start(runner, session_factory, user, conv.id, Viewer())
    gate.set()
    await finish(runner)


def _hold_slot_for(conv_id, gate: asyncio.Event):
    async def body(ctx) -> None:
        ctx.bind_conversation(conv_id)
        await ctx.acquire_slot(5)
        await gate.wait()

    return body


# --- a paused turn is never dead ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_paused_turn_is_never_judged_dead_or_still_working(session_factory, runner):
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    await paused(runner, session_factory, user, conv, viewer, loop, dispatches)
    await finish(runner)

    async def age_the_heartbeat() -> None:
        async with session_factory() as s:
            await s.execute(
                update(Message)
                .where(Message.conversation_id == conv.id, Message.role == "user")
                .values(
                    heartbeat_at=Message.heartbeat_at - __import__("datetime").timedelta(days=2)
                )
            )
            await s.commit()

    await age_the_heartbeat()  # decades of "no beat" change nothing for a paused turn
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry.allowed is False and retry.running is False
    assert retry.can_continue is False and retry.turn_status == "paused"
    assert retry.heartbeat_age_ms is None
    async with session_factory() as s:
        prompt = (
            (await s.execute(select(Message).where(Message.conversation_id == conv.id)))
            .scalars()
            .first()
        )
        eligibility = await retry_eligibility(s, conv.id, prompt)
        assert not eligibility.allowed and not eligibility.may_be_running
        with pytest.raises(RetryNotAllowed):
            await load_retry_target(s, conv.id, user.id, prompt.id)


# --- a resume that cannot be read ends failed, offering Retry --------------------------------


@pytest.mark.asyncio
async def test_a_resume_that_is_no_longer_possible_ends_failed_with_retry(session_factory, runner):
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    question = await paused(runner, session_factory, user, conv, viewer, loop, dispatches)
    async with session_factory() as s:
        await s.execute(
            update(Message)
            .where(Message.conversation_id == conv.id, Message.role == "user")
            .values(turn_checkpoint=b"not a valid checkpoint")
        )
        await s.commit()
    resumed = Viewer()
    assert await answer(runner, session_factory, user, question["request_id"], True, resumed)
    await until(lambda: resumed.of_type("error") != [])
    await finish(runner)
    [error] = resumed.of_type("error")
    assert error["code"] == "paused_resume_failed" and error["retryable"] is True
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry.allowed is True and retry.running is False
    assert (await prompt_row(session_factory, conv.id)).turn_status == "ended"
    # The reason survives a reload as an error reply: Retry, no Continue.
    assert retry.last_error_code == "paused_resume_failed" and retry.can_continue is False
    assert [m.role for m in await _fetch_messages(session_factory, conv.id)] == [
        "user",
        "assistant",
    ]


# --- the desktop ----------------------------------------------------------------------------


class DesktopSocket:
    """A relay-capable desktop connection as the relay registry holds it."""

    def __init__(self, *, drop_on_send: bool = False) -> None:
        self.sent: list[dict] = []
        self.pending = PendingReplyRegistry()
        self.drop_on_send = drop_on_send
        self.connection = RelayConnection(websocket=self, pending_replies=self.pending)

    async def send_json(self, frame: dict) -> None:
        self.sent.append(frame)
        if self.drop_on_send:
            # The desktop goes away while the call waits for its result.
            asyncio.get_running_loop().call_later(0.05, self._drop)

    def _drop(self) -> None:
        # What the endpoint's teardown does when the socket closes.
        for user_id in list(relay_registry._by_user):
            relay_registry.deregister(user_id, self.connection)
        self.pending.cancel_all()

    def answer_with(self, result: dict) -> None:
        request_id = self.sent[-1]["request_id"]
        self.pending.resolve(request_id, {"ok": True, "result": result})


async def desktop_world(maker):
    async with maker() as s:
        provider = await _make_provider(s)
        model = await _make_model(s, provider.id)
        server = McpServer(display_name=f"Local {uuid.uuid4().hex[:6]}", kind="local")
        s.add(server)
        await s.flush()
        s.add(
            LocalMcpServer(
                id=server.id,
                command="true",
                declared_manifest={
                    "tools": [
                        {
                            "name": "read_file",
                            "inputSchema": {"type": "object"},
                            # Read-only: it must not ask before running.
                            "annotations": {"readOnlyHint": True},
                        }
                    ]
                },
            )
        )
        user = await _make_user_in(s)
        persona = await make_persona(s, model_id=model.id, name=f"d-{uuid.uuid4().hex[:6]}")
        await attach_server(s, persona.id, server.id, None)
        await connect(s, user.id, persona.id)
        conv = await conversation_selecting(s, user.id, persona.id)
        await s.commit()
        return user, conv


class LocalLoop:
    """Calls ``read_file`` until it has seen ``calls`` tool results (new
    arguments each time), then answers."""

    def __init__(self, calls: int = 1) -> None:
        self.calls = calls
        self.return_texts: list[str] = []

    def model(self) -> FunctionModel:
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content=SUMMARY)])
            self.return_texts = [
                str(p.content)
                for m in messages
                if isinstance(m, ModelRequest)
                for p in m.parts
                if isinstance(p, ToolReturnPart)
            ]
            n = len(self.return_texts)
            if n < self.calls:
                return ModelResponse(parts=[ToolCallPart(tool_name="read_file", args={"n": n})])
            return ModelResponse(parts=[TextPart(content=DONE)])

        return streamed(fn)


@pytest.fixture
def no_desktop():
    relay_registry._by_user.clear()
    # with none on this process the turn asks the other processes over
    # the bus before it pauses; nobody answers here, so keep the wait short.
    with patch("backend.api.relay_bus.BUS_RELAY_PRESENCE_TIMEOUT_SECONDS", 0.15):
        yield
    relay_registry._by_user.clear()


@pytest.mark.asyncio
async def test_no_desktop_pauses_the_turn_and_the_next_announce_resumes_it(
    session_factory, runner, no_desktop
):
    user, conv = await desktop_world(session_factory)
    loop = LocalLoop()

    async def _resolve(model_id, _db):
        return loop.model()

    viewer = Viewer()
    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        start(runner, session_factory, user, conv.id, viewer)
        await until(lambda: any(f["status"] == "paused" for f in viewer.of_type("turn_state")))
        await idle(runner)
        # Nothing was dispatched; the turn holds no task and says why.
        state_frame = [f for f in viewer.of_type("turn_state") if f["status"] == "paused"][-1]
        assert state_frame["wait_reason"] == "desktop"
        assert viewer.of_type("tool_limit_prompt") == []
        assert viewer.of_type("error") == []
        await until(lambda: runner._turns == set())
        assert runner.running_for(user.id) == 0
        prompt = await prompt_row(session_factory, conv.id)
        assert prompt.turn_status == "paused" and prompt.turn_wait_reason == "desktop"
        stored = await stored_state(session_factory, user.id, prompt.turn_checkpoint)
        assert stored.calls == () and stored.pause.kind == "desktop"
        detail = await _get_conversation_detail(user, conv.id)
        assert detail.active_turn.status == "paused" and detail.active_turn.wait_reason == "desktop"
        assert detail.active_turn.question is None

        # The desktop connects: the user's next announce resumes the turn, and
        # the local call goes to the NEW relay.
        desktop = DesktopSocket()
        relay_registry.register(str(user.id), desktop.connection)
        started = await resume_desktop_paused_turns(runner=runner, user_id=user.id)
        await run_queued(runner)
        assert started == 1
        await until(lambda: len(desktop.sent) == 1)
        assert desktop.sent[0]["type"] == "local_dispatch_request"
        assert desktop.sent[0]["tool"] == "read_file"
        desktop.answer_with({"content": [{"type": "text", "text": "file contents"}]})
        await until(lambda: viewer.of_type("response") != [])
        await finish(runner)
    assert len(desktop.sent) == 1
    # A second announce finds nothing paused.
    assert await resume_desktop_paused_turns(runner=runner, user_id=user.id) == 0


@pytest.mark.asyncio
async def test_a_desktop_that_drops_mid_call_loses_that_result_and_the_turn_goes_on(
    session_factory, runner, no_desktop
):
    user, conv = await desktop_world(session_factory)
    loop = LocalLoop(calls=2)
    desktop = DesktopSocket(drop_on_send=True)
    relay_registry.register(str(user.id), desktop.connection)

    async def _resolve(model_id, _db):
        return loop.model()

    viewer = Viewer()
    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        start(runner, session_factory, user, conv.id, viewer)
        await until(lambda: any(f["status"] == "paused" for f in viewer.of_type("turn_state")))
        await finish(runner)
    # The first call was sent once and its result was lost; it was not sent
    # again. The model was told so, and its NEXT local call (no desktop any more)
    # paused the turn.
    assert len(desktop.sent) == 1
    assert any(CALL_DESKTOP_LOST_RESULT in text for text in loop.return_texts)
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_status == "paused" and prompt.turn_wait_reason == "desktop"
    stored = await stored_state(session_factory, user.id, prompt.turn_checkpoint)
    assert len(stored.calls) == 1
    assert stored.calls[0].result["isError"] is True
    assert CALL_DESKTOP_LOST_RESULT in str(stored.calls[0].result)
    relay_registry.deregister(str(user.id), desktop.connection)


@pytest.mark.asyncio
async def test_a_desktop_that_arrived_while_the_turn_was_pausing_resumes_it_at_once(
    session_factory, runner, no_desktop
):
    """The desktop's announce can land between the turn finding no relay and its
    pause being stored (that announce found nothing to resume): the pausing
    turn looks again once it is stored."""
    user, conv = await desktop_world(session_factory)
    loop = LocalLoop()

    async def _resolve(model_id, _db):
        return loop.model()

    viewer = Viewer()
    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        start(runner, session_factory, user, conv.id, viewer)
        await until(lambda: any(f["status"] == "paused" for f in viewer.of_type("turn_state")))
        await until(lambda: runner._turns == set())
        # Still no desktop: nothing resumes.
        assert await resume_if_desktop_arrived(runner=runner, user_id=user.id) == 0
        assert (await prompt_row(session_factory, conv.id)).turn_status == "paused"
        desktop = DesktopSocket()
        relay_registry.register(str(user.id), desktop.connection)
        assert await resume_if_desktop_arrived(runner=runner, user_id=user.id) == 1
        await run_queued(runner)
        await until(lambda: len(desktop.sent) == 1)
        desktop.answer_with({"content": [{"type": "text", "text": "file contents"}]})
        await until(lambda: viewer.of_type("response") != [])
        await finish(runner)


# --- A Stop while the resumed attempt is queued keeps Continue ---------


class _OtherRunningTurn:
    """Another conversation of the user has a turn RUNNING (a database row, as a
    runner's claim writes it): it fills their single running slot until
    ``release``."""

    def __init__(self, maker, message_id) -> None:
        self._maker = maker
        self._message_id = message_id

    async def release(self) -> None:
        async with self._maker() as s:
            await s.execute(
                update(Message)
                .where(Message.id == self._message_id)
                .values(turn_status="ended", heartbeat_ended=True)
            )
            await s.commit()


async def _limit_one(user_runner, session_factory, user):
    """Another conversation of *user* holds their single running slot."""
    import uuid as _u

    from sqlalchemy import func

    other = await _second_conversation(session_factory, user)
    row = Message(
        conversation_id=other.id,
        sequence=1,
        role="user",
        content=b"x",
        turn_status="running",
        heartbeat_at=func.clock_timestamp(),
        heartbeat_claim=_u.uuid4(),
        heartbeat_ended=False,
    )
    async with session_factory() as s:
        s.add(row)
        await s.commit()
        message_id = row.id
    return _OtherRunningTurn(session_factory, message_id)


def _one_slot():
    from backend.services import chat_turn

    return (
        patch.object(chat_turn, "get_user_running_turns_limit", return_value=1),
        patch("backend.turns.chat_runner.get_user_running_turns_limit", return_value=1),
    )


async def _assert_stopped_keeps_continue(session_factory, user, conv, error: dict, calls: int):
    assert error["code"] == "stopped" and error["can_continue"] is True
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry.allowed is True and retry.can_continue is True
    assert retry.last_error_code == "stopped"
    reply = (await _fetch_messages(session_factory, conv.id))[-1]
    state = await stored_state(session_factory, user.id, reply.resume_state)
    assert len(state.calls) == calls and state.pause is None and state.pause_answer is None


@pytest.mark.asyncio
async def test_stop_while_a_resumed_soft_limit_attempt_is_queued_keeps_continue(session_factory):
    user, conv = await soft_world(session_factory)
    r = InProcessTurnRunner(8)
    set_turn_runner(r)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    try:
        question = await paused(r, session_factory, user, conv, viewer, loop, dispatches)
        resumed = Viewer()
        l1, l2 = _one_slot()
        p1, p2 = patched(loop, dispatches)
        with p1, p2, l1, l2:
            gate = await _limit_one(r, session_factory, user)
            assert await answer(r, session_factory, user, question["request_id"], True, resumed)
            await until(
                lambda: any(f.get("status") == "queued" for f in resumed.of_type("turn_state"))
            )
            # a Stop reaches a turn waiting in the database queue by
            # taking it out of the queue.
            assert await stop_queued_turn(r, actor_of(user), conv.id) is not None
            await until(lambda: resumed.of_type("error") != [])
            await gate.release()
            await run_queued(r)
            await finish(r)
        await _assert_stopped_keeps_continue(
            session_factory, user, conv, resumed.of_type("error")[0], 2
        )
    finally:
        await r.shutdown(0.2)
        set_turn_runner(None)


@pytest.mark.asyncio
async def test_stop_while_a_desktop_resumed_attempt_is_queued_keeps_continue(
    session_factory, no_desktop
):
    user, conv = await desktop_world(session_factory)
    r = InProcessTurnRunner(8)
    set_turn_runner(r)
    loop = LocalLoop(calls=2)
    desktop = DesktopSocket(drop_on_send=True)
    relay_registry.register(str(user.id), desktop.connection)

    async def _resolve(model_id, _db):
        return loop.model()

    viewer = Viewer()
    try:
        with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
            start(r, session_factory, user, conv.id, viewer)
            await until(lambda: any(f["status"] == "paused" for f in viewer.of_type("turn_state")))
            await finish(r)
            l1, l2 = _one_slot()
            with l1, l2:
                gate = await _limit_one(r, session_factory, user)
                relay_registry.register(str(user.id), DesktopSocket().connection)
                assert await resume_desktop_paused_turns(runner=r, user_id=user.id) == 1
                await until(
                    lambda: any(f.get("status") == "queued" for f in viewer.of_type("turn_state"))
                )
                assert await stop_queued_turn(r, actor_of(user), conv.id) is not None
                await until(lambda: viewer.of_type("error") != [])
                await gate.release()
                await run_queued(r)
                await finish(r)
        await _assert_stopped_keeps_continue(
            session_factory, user, conv, viewer.of_type("error")[0], 1
        )
    finally:
        relay_registry._by_user.clear()
        await r.shutdown(0.2)
        set_turn_runner(None)


@pytest.mark.asyncio
async def test_stop_while_a_continue_of_a_stopped_turn_is_queued_keeps_continue(session_factory):
    user, conv = await soft_world(session_factory)
    r = InProcessTurnRunner(8)
    set_turn_runner(r)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    try:
        await paused(r, session_factory, user, conv, viewer, loop, dispatches)
        await stop_paused_turn(r, actor_of(user), conv.id)
        await finish(r)
        prompt = await prompt_row(session_factory, conv.id)
        again = Viewer()
        l1, l2 = _one_slot()
        p1, p2 = patched(loop, dispatches)
        with p1, p2, l1, l2:
            gate = await _limit_one(r, session_factory, user)
            await intake(
                r,
                session_factory,
                user,
                again,
                {"message": "", "conversation_id": str(conv.id), "resume_of": str(prompt.id)},
            )
            await until(
                lambda: any(f.get("status") == "queued" for f in again.of_type("turn_state"))
            )
            assert await stop_queued_turn(r, actor_of(user), conv.id) is not None
            await until(lambda: again.of_type("error") != [])
            await gate.release()
            await run_queued(r)
            await finish(r)
        await _assert_stopped_keeps_continue(
            session_factory, user, conv, again.of_type("error")[0], 2
        )
    finally:
        await r.shutdown(0.2)
        set_turn_runner(None)


# --- The pause racing a Stop or an answer ------------------------------


def _slow_pause(*, before: asyncio.Event | None = None, after_commit: asyncio.Event | None = None):
    from backend.api import chat as chat_module

    real = chat_module.pause_turn_attempt

    async def slow(*a, **kw):
        if before is not None:
            await before.wait()
        ok = await real(*a, **kw)
        if after_commit is not None:
            after_commit.set()
            await asyncio.sleep(0.8)
        return ok

    return patch.object(chat_module, "pause_turn_attempt", side_effect=slow)


@pytest.mark.asyncio
async def test_a_stop_after_the_pause_is_stored_leaves_one_stopped_attempt_and_no_stale_frames(
    session_factory, runner
):
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    stored = asyncio.Event()
    p1, p2 = patched(loop, dispatches)
    with p1, p2, _slow_pause(after_commit=stored):
        start(runner, session_factory, user, conv.id, viewer)
        await asyncio.wait_for(stored.wait(), 10)
        frames = await stop_paused_turn(runner, actor_of(user), conv.id)
        assert frames is not None
        await finish(runner)
    # The old task said nothing more: no question, no `paused` state.
    assert viewer.of_type("tool_limit_prompt") == []
    assert all(f["status"] != "paused" for f in viewer.of_type("turn_state"))
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry.allowed is True and retry.can_continue is True
    assert retry.last_error_code == "stopped" and retry.turn_status == "ended"


@pytest.mark.asyncio
async def test_an_answer_after_the_pause_is_stored_is_not_followed_by_stale_frames(
    session_factory, runner
):
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    stored = asyncio.Event()
    resumed = Viewer()
    p1, p2 = patched(loop, dispatches)
    with p1, p2, _slow_pause(after_commit=stored):
        start(runner, session_factory, user, conv.id, viewer)
        await asyncio.wait_for(stored.wait(), 10)
        claim = (await prompt_row(session_factory, conv.id)).heartbeat_claim
        assert await answer(
            runner, session_factory, user, claim.hex, True, resumed, wait_for_start=True
        )
        await until(lambda: resumed.of_type("response") != [])
        await finish(runner)
    assert viewer.of_type("tool_limit_prompt") == []
    assert all(f["status"] != "paused" for f in viewer.of_type("turn_state"))
    # The final state the watchers were told is the resumed attempt's, not a stale pause.
    assert (await prompt_row(session_factory, conv.id)).turn_status == "ended"


@pytest.mark.asyncio
async def test_a_stop_refused_while_the_turn_stores_its_pause_stops_the_paused_turn(
    session_factory, runner
):
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    gate = asyncio.Event()
    p1, p2 = patched(loop, dispatches)
    with p1, p2, _slow_pause(before=gate):
        start(runner, session_factory, user, conv.id, viewer)
        # The run has ended (the turn is finishing) but the pause is not stored yet.
        await until(lambda: any(t._finishing for t in runner._turns))
        assert await runner.stop(TurnAddress(conv.id), requested_by=user.id) is False
        gate.set()
        await until(lambda: viewer.of_type("error") != [])
        await finish(runner)
    [error] = viewer.of_type("error")
    assert error["code"] == "stopped" and error["can_continue"] is True
    assert viewer.of_type("tool_limit_prompt") == []
    prompt = await prompt_row(session_factory, conv.id)
    assert prompt.turn_status == "ended"
    detail = await _get_conversation_detail(user, conv.id)
    retry = [m for m in detail.messages if m.role == "user"][-1].retry
    assert retry.can_continue is True and retry.last_error_code == "stopped"


@pytest.mark.asyncio
async def test_the_pausing_attempts_audit_row_is_written_before_the_pause_is_stored(
    session_factory, runner
):
    from backend.api import chat as chat_module

    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    seen: list[str] = []
    real_audit = chat_module.write_audit_event
    real_pause = chat_module.pause_turn_attempt

    def audit(**kw):
        seen.append("audit")
        return real_audit(**kw)

    async def pause(*a, **kw):
        seen.append("pause")
        return await real_pause(*a, **kw)

    p1, p2 = patched(loop, dispatches)
    with (
        p1,
        p2,
        patch.object(chat_module, "write_audit_event", side_effect=audit),
        patch.object(chat_module, "pause_turn_attempt", side_effect=pause),
    ):
        start(runner, session_factory, user, conv.id, viewer)
        await until(lambda: viewer.of_type("tool_limit_prompt") != [])
        await finish(runner)
    assert seen == ["audit", "pause"]  # one audit row, scheduled first


# --- A client cannot forge a resume ------------------------------------


def test_a_client_frame_loses_the_server_only_keys():
    from backend.api.chat_pauses import client_turn_frame

    forged = {
        "message": "x",
        "conversation_id": "c",
        "resume_paused": {"message_id": "m", "claim": "k"},
        "paused_turn_id": "t",
    }
    assert client_turn_frame(forged) == {"message": "x", "conversation_id": "c"}


def test_the_endpoint_strips_the_server_only_keys_from_client_turn_frames():
    """Pins the wiring: `_start_turn` passes every client frame through
    `client_turn_frame` (the closure cannot be driven without a socket)."""
    import inspect

    from backend.api import chat as chat_module

    assert "data = client_turn_frame(data)" in inspect.getsource(chat_module._handle_chat)


@pytest.mark.asyncio
async def test_a_forged_resume_naming_another_conversations_paused_prompt_changes_nothing(
    session_factory, runner
):
    user, conv = await soft_world(session_factory)
    viewer, loop, dispatches = Viewer(), Loop(), Dispatches()
    question = await paused(runner, session_factory, user, conv, viewer, loop, dispatches)
    await finish(runner)
    prompt = await prompt_row(session_factory, conv.id)
    other = await _second_conversation(session_factory, user)
    forged = {
        "message": "",
        "conversation_id": str(other.id),
        "resume_paused": {"message_id": str(prompt.id), "claim": question["request_id"]},
    }
    v2 = Viewer()
    start(runner, session_factory, user, other.id, v2, forged)
    await finish(runner)
    after = await prompt_row(session_factory, conv.id)
    assert after.turn_status == "paused" and after.turn_checkpoint is not None
    assert after.heartbeat_ended is True
    # ...and the still-paused turn can be answered as usual.
    assert (await _fetch_messages(session_factory, conv.id))[-1].role == "user"


# --- A failed send cannot loop -----------------------------------------


@pytest.mark.asyncio
async def test_a_send_that_fails_on_a_closed_socket_pauses_and_drops_the_dead_connection(
    no_desktop,
):
    import uuid as _uuid

    from backend.agents.exceptions import TurnPausedError
    from backend.api.chat import _dispatch_local_tool_via_relay

    class Closed:
        async def send_json(self, frame):
            raise RuntimeError('Cannot call "send" once a close message has been sent.')

    user_id = _uuid.uuid4()
    conn = RelayConnection(websocket=Closed(), pending_replies=PendingReplyRegistry())
    relay_registry.register(str(user_id), conn)
    with pytest.raises(TurnPausedError):
        await _dispatch_local_tool_via_relay(user_id, _uuid.uuid4(), "S", "t", {}, can_pause=True)
    # The dead connection is gone, so a resume has nothing to be routed to.
    assert relay_registry.get_active(str(user_id)) is None
    assert await resume_if_desktop_arrived(runner=InProcessTurnRunner(2), user_id=user_id) == 0


@pytest.mark.asyncio
async def test_any_other_send_failure_is_a_tool_error_not_a_pause(no_desktop):
    import uuid as _uuid

    from backend.api.chat import _dispatch_local_tool_via_relay
    from backend.mcp_client.client import McpCallError

    class Broken:
        async def send_json(self, frame):
            raise ValueError("cannot serialise the arguments")

    user_id = _uuid.uuid4()
    conn = RelayConnection(websocket=Broken(), pending_replies=PendingReplyRegistry())
    relay_registry.register(str(user_id), conn)
    with pytest.raises(McpCallError):
        await _dispatch_local_tool_via_relay(user_id, _uuid.uuid4(), "S", "t", {}, can_pause=True)
