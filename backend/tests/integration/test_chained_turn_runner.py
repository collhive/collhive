# ruff: noqa: F811 - the shared fixtures are imported from test_detached_turns by name
"""A chained turn through the real engine: the real ``Supervisor``, ``PersonaSubagent``s and tool
loop over ``FunctionModel``s (only model resolution and the MCP dispatch patched), run by the real
``InProcessTurnRunner`` and the chat runner queue.

Two personas are selected. The router sends the request to the first, then - asked after its
answer - to the second, whose tool loop reaches its soft tool-call limit and PAUSES at that step.
Pins: the first answer stays, the pause stores the second step's checkpoint, the answer resumes
THAT persona only (the first is not asked again, the router is not asked again), and the finished
turn reloads as two answers, the second marked as a chained step.
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import patch

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select

from backend.api.chat_pauses import answer_paused_question
from backend.db.models.governance import AgentTraceEvent
from backend.services.chain_steps import load_chain_state
from backend.tests.fixtures.chat_queue import run_queued
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    conversation_selecting,
    make_persona,
)
from backend.tests.fixtures.waits import idle
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    PROMPT,
    Viewer,
    _get_conversation_detail,
    _truncate_after,
    finish,
    prompt_row,
    runner,
    session_factory,
    start,
    until,
)
from backend.tests.integration.test_failed_turn_persistence import _fetch_messages
from backend.tests.integration.test_paused_turns import DONE, Dispatches, Loop, reply
from backend.tests.integration.test_persona_routing import (
    _make_model,
    _make_provider,
    _make_user,
    _set_supervisor_model,
)
from backend.tests.integration.test_repeat_call_guard import _READ, _server
from backend.turns import TurnAddress
from backend.turns.in_process import _Turn

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


class World:
    """Two personas: Alpha answers in one call; Beta loops over a tool."""


async def chain_world(maker, *, soft: int = 2, hard: int = 6):
    w = World()
    async with maker() as s:
        provider = await _make_provider(s)
        supervisor_model = await _make_model(s, provider.id)
        await _set_supervisor_model(s, supervisor_model.id)
        w.model_a = await _make_model(s, provider.id)
        w.model_b = await _make_model(s, provider.id)
        server = await _server(s, {"get_balance": _READ})
        w.user = await _make_user(s)
        w.alpha = await make_persona(
            s, model_id=w.model_a.id, name=f"alpha-{uuid.uuid4().hex[:6]}", description="Writes"
        )
        w.beta = await make_persona(
            s, model_id=w.model_b.id, name=f"beta-{uuid.uuid4().hex[:6]}", description="Costs"
        )
        await attach_server(s, w.beta.id, server.id, None)
        w.beta.tool_call_soft_limit = soft
        w.beta.tool_call_hard_limit = hard
        for p in (w.alpha, w.beta):
            await connect(s, w.user.id, p.id)
        w.conv = await conversation_selecting(s, w.user.id, w.alpha.id, w.beta.id)
        await s.commit()
    return w


class Router:
    """The Supervisor's model: the first call picks Alpha; the "next persona" call (it is
    offered ``done``) picks Beta."""

    def __init__(self, w) -> None:
        self.w = w
        self.first = 0
        self.next = 0

    def model(self) -> FunctionModel:
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if any(t.name == "done" for t in info.output_tools):
                self.next += 1
                target = self.w.beta.id
            else:
                self.first += 1
                target = self.w.alpha.id
            return ModelResponse(
                parts=[ToolCallPart(tool_name="route", args={"persona_id": str(target)})]
            )

        return FunctionModel(fn)


class Alpha:
    def __init__(self) -> None:
        self.runs = 0

    def model(self) -> FunctionModel:
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.runs += 1
            return ModelResponse(parts=[TextPart(content="Alpha wrote the plan.")])

        return FunctionModel(fn)


def patches(w, router: Router, alpha: Alpha, loop: Loop, dispatches: Dispatches):
    async def _persona_model(model_id, _db):
        return alpha.model() if model_id == w.model_a.id else loop.model()

    async def _router_model(model_id, _db):
        return router.model()

    return (
        patch("backend.agents.supervisor.resolve_model", side_effect=_router_model),
        patch("backend.agents.groups.base.resolve_model", side_effect=_persona_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=dispatches.call_tool),
    )


async def persona_of(maker, message) -> uuid.UUID | None:
    async with maker() as s:
        rows = (
            (
                await s.execute(
                    select(AgentTraceEvent.payload).where(
                        AgentTraceEvent.audit_event_id == message.audit_event_id,
                        AgentTraceEvent.event_type == "group_routed",
                    )
                )
            )
            .scalars()
            .all()
        )
    return uuid.UUID(rows[0]["persona_id"]) if rows else None


@pytest.mark.asyncio
async def test_a_pause_at_the_second_step_resumes_that_persona_only(session_factory, runner):
    w = await chain_world(session_factory)
    router, alpha, loop, dispatches = Router(w), Alpha(), Loop(calls=3), Dispatches()
    p1, p2, p3 = patches(w, router, alpha, loop, dispatches)
    viewer = Viewer()
    noted: list[int] = []
    real_note = _Turn.note_chain_step

    def _record(turn, step):
        noted.append(step)
        real_note(turn, step)

    with p1, p2, p3, patch.object(_Turn, "note_chain_step", _record):
        start(runner, session_factory, w.user, w.conv.id, viewer)
        await until(lambda: viewer.of_type("tool_limit_prompt") != [])
        await idle(runner)

        # The read of the conversation names the paused step, so a reload draws its card.
        detail = await _get_conversation_detail(w.user, w.conv.id)
        assert (detail.active_turn.status, detail.active_turn.chain_step) == ("paused", 1)

        # Alpha's bubble is written and stays; Beta's step is paused, holding no task.
        messages = await _fetch_messages(session_factory, w.conv.id)
        assert [m.role for m in messages] == ["user", "assistant"]
        assert messages[1].chain_step is None
        assert await persona_of(session_factory, messages[1]) == w.alpha.id
        prompt = await prompt_row(session_factory, w.conv.id)
        assert prompt.turn_status == "paused" and prompt.turn_wait_reason == "tool_limit"
        assert [f["type"] for f in viewer.frames if f["type"] in ("response", "chain_step")] == [
            "response",
            "chain_step",
        ]
        step = viewer.of_type("chain_step")[0]
        question = viewer.of_type("tool_limit_prompt")[0]
        assert question["turn_id"] == step["turn_id"]
        assert (alpha.runs, router.first, router.next) == (1, 1, 1)

        # Answering Continue resumes Beta (no router call, Alpha not asked again).
        took = await answer_paused_question(
            reply(question["request_id"], True),
            runner=runner,
            user_id=w.user.id,
            origin=viewer,
        )
        assert took is True
        await run_queued(runner)
        await finish(runner)

    assert (alpha.runs, router.first, router.next) == (1, 1, 1)
    # Every step noted its number to the runner as it started: the first, the second, and
    # the second again when its pause was answered (no `chain_step` frame for that one).
    assert noted == [0, 1, 1]
    messages = await _fetch_messages(session_factory, w.conv.id)
    assert [m.chain_step for m in messages[1:]] == [None, 1]
    assert await persona_of(session_factory, messages[2]) == w.beta.id
    responses = viewer.of_type("response")
    assert [r["content"] for r in responses] == ["Alpha wrote the plan.", DONE]
    assert responses[0]["turn_id"] != responses[1]["turn_id"]
    # The calls made before the pause are not made again.
    assert dispatches.args == [0, 1]
    prompt = await prompt_row(session_factory, w.conv.id)
    assert prompt.turn_status == "ended" and prompt.heartbeat_ended is True
    async with session_factory() as s:
        state = await load_chain_state(s, w.conv.id, prompt, w.user.id)
    assert state.step == 2 and [a.persona_id for a in state.answers] == [w.alpha.id, w.beta.id]


@pytest.mark.asyncio
async def test_stop_at_the_second_step_keeps_the_first_bubble_and_a_retry_runs_the_second_only(
    session_factory, runner
):
    w = await chain_world(session_factory, soft=50, hard=60)
    router, alpha, dispatches = Router(w), Alpha(), Dispatches()
    in_tool = asyncio.Event()
    real_call = dispatches.call_tool

    async def slow(base_url, server_name, tool_name, arguments, **kwargs):
        result = await real_call(base_url, server_name, tool_name, arguments, **kwargs)
        in_tool.set()
        await asyncio.sleep(60)
        return result

    loop = Loop(calls=5)
    p1, p2, _ = patches(w, router, alpha, loop, dispatches)
    viewer = Viewer()
    with p1, p2, patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=slow):
        start(runner, session_factory, w.user, w.conv.id, viewer)
        await in_tool.wait()
        assert await runner.stop(TurnAddress(w.conv.id), requested_by=w.user.id) is True
        await finish(runner)

    messages = await _fetch_messages(session_factory, w.conv.id)
    # Alpha's bubble is kept; Beta's stopped step is stored as its own (chained) reply.
    assert [m.chain_step for m in messages[1:]] == [None, 1]
    [error] = viewer.of_type("error")
    assert error["code"] == "stopped" and error["retryable"] is True

    # Retry: only Beta's step runs again; Alpha and the router are not asked.
    retry_viewer = Viewer()
    loop2 = Loop(calls=1)
    q1, q2, q3 = patches(w, router, alpha, loop2, Dispatches())
    with q1, q2, q3:
        start(
            runner,
            session_factory,
            w.user,
            w.conv.id,
            retry_viewer,
            {
                "message": "",
                "conversation_id": str(w.conv.id),
                "retry_of": str(messages[0].id),
            },
        )
        await until(lambda: retry_viewer.of_type("response") != [])
        await finish(runner)
    assert (alpha.runs, router.first, router.next) == (1, 1, 1)
    messages = await _fetch_messages(session_factory, w.conv.id)
    assert [m.chain_step for m in messages[1:]] == [None, 1, 1]
    assert await persona_of(session_factory, messages[3]) == w.beta.id
    assert retry_viewer.of_type("response")[0]["content"] == DONE


async def _paused_at_beta(runner, w, router, alpha, loop, dispatches, viewer, maker):
    p1, p2, p3 = patches(w, router, alpha, loop, dispatches)
    with p1, p2, p3:
        start(runner, maker, w.user, w.conv.id, viewer)
        await until(lambda: viewer.of_type("tool_limit_prompt") != [])
        await idle(runner)


@pytest.mark.asyncio
async def test_stopping_a_step_paused_after_the_first_stays_in_that_steps_bubble(
    session_factory, runner
):
    from backend.api.chat_pauses import stop_paused_turn
    from backend.services._conversations_persistence import retry_eligibility
    from backend.services.actor import Actor

    w = await chain_world(session_factory)
    router, alpha, loop, dispatches = Router(w), Alpha(), Loop(calls=3), Dispatches()
    viewer = Viewer()
    await _paused_at_beta(runner, w, router, alpha, loop, dispatches, viewer, session_factory)

    actor = Actor(id=w.user.id, email=w.user.email, display_name="x", role="user")
    frames = await stop_paused_turn(runner, actor, w.conv.id)
    await finish(runner)
    assert frames[0]["code"] == "stopped" and frames[0]["retryable"] is True

    messages = await _fetch_messages(session_factory, w.conv.id)
    # Beta's stopped reply is Beta's bubble, not a retry variant of Alpha's.
    assert [m.chain_step for m in messages[1:]] == [None, 1]
    assert messages[2].chain_persona_id == w.beta.id
    prompt = await prompt_row(session_factory, w.conv.id)
    async with session_factory() as s:
        state = await load_chain_state(s, w.conv.id, prompt, w.user.id)
        eligibility = await retry_eligibility(s, w.conv.id, prompt)
    # The chain stands at Beta's step with Alpha's answer kept; Retry and Continue are offered.
    assert state.step == 1 and state.failed_persona_id == w.beta.id
    assert [a.persona_id for a in state.answers] == [w.alpha.id]
    assert eligibility.allowed is True and eligibility.can_resume is True
    # The reload groups it as a chained step (the client's rule: a step past the first).
    assert [m.chain_step for m in messages if m.role == "assistant"] == [None, 1]


@pytest.mark.asyncio
async def test_a_stop_between_two_steps_ends_the_chain_with_the_first_bubble(
    session_factory, runner
):
    import backend.api.chat as chat_module

    w = await chain_world(session_factory)
    router, alpha, loop, dispatches = Router(w), Alpha(), Loop(calls=0), Dispatches()
    real_mark = chat_module.mark_chain_step

    async def stop_then_mark(*args, **kwargs):
        # Alpha's answer is stored and the turn is closing it down: Stop lands now.
        await runner.stop(TurnAddress(w.conv.id), requested_by=w.user.id)
        return await real_mark(*args, **kwargs)

    p1, p2, p3 = patches(w, router, alpha, loop, dispatches)
    viewer = Viewer()
    with p1, p2, p3, patch.object(chat_module, "mark_chain_step", stop_then_mark):
        start(runner, session_factory, w.user, w.conv.id, viewer)
        await until(lambda: viewer.of_type("response") != [])
        await finish(runner)

    messages = await _fetch_messages(session_factory, w.conv.id)
    assert [m.role for m in messages] == ["user", "assistant"]
    assert viewer.of_type("chain_step") == [] and viewer.of_type("error") == []
    assert router.next == 0 and loop.n == 0
    prompt = await prompt_row(session_factory, w.conv.id)
    assert prompt.heartbeat_ended is True and prompt.turn_status == "ended"


@pytest.mark.asyncio
async def test_continue_of_a_stopped_second_step_resumes_that_persona_only(session_factory, runner):
    w = await chain_world(session_factory, soft=50, hard=60)
    router, alpha, dispatches = Router(w), Alpha(), Dispatches()
    in_tool = asyncio.Event()
    real_call = dispatches.call_tool

    async def slow(base_url, server_name, tool_name, arguments, **kwargs):
        result = await real_call(base_url, server_name, tool_name, arguments, **kwargs)
        if arguments["n"] == 1:
            in_tool.set()
            await asyncio.sleep(60)
        return result

    loop = Loop(calls=2)
    p1, p2, _ = patches(w, router, alpha, loop, dispatches)
    viewer = Viewer()
    with p1, p2, patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=slow):
        start(runner, session_factory, w.user, w.conv.id, viewer)
        await in_tool.wait()
        assert await runner.stop(TurnAddress(w.conv.id), requested_by=w.user.id) is True
        await finish(runner)
    messages = await _fetch_messages(session_factory, w.conv.id)
    assert [m.chain_step for m in messages[1:]] == [None, 1]
    [error] = viewer.of_type("error")
    assert error["code"] == "stopped" and error["can_continue"] is True

    resumed = Viewer()
    q1, q2, q3 = patches(w, router, alpha, Loop(calls=0), dispatches)
    with q1, q2, q3:
        start(
            runner,
            session_factory,
            w.user,
            w.conv.id,
            resumed,
            {"message": "", "conversation_id": str(w.conv.id), "resume_of": str(messages[0].id)},
        )
        await until(lambda: resumed.of_type("response") != [])
        await finish(runner)
    # Alpha and the router are not asked again; the stopped call is not dispatched twice.
    assert (alpha.runs, router.first, router.next) == (1, 1, 1)
    assert dispatches.args.count(1) == 1
    messages = await _fetch_messages(session_factory, w.conv.id)
    assert [m.chain_step for m in messages[1:]] == [None, 1, 1]
    assert messages[3].chain_persona_id == w.beta.id
    assert resumed.of_type("response")[0]["content"] == DONE


@pytest.mark.asyncio
async def test_a_retry_after_the_failed_persona_was_deselected_closes_the_step(
    session_factory, runner
):
    from sqlalchemy import delete

    from backend.db.models.conversations import ConversationPersona

    w = await chain_world(session_factory, soft=50, hard=60)
    router, alpha, dispatches = Router(w), Alpha(), Dispatches()
    in_tool = asyncio.Event()
    real_call = dispatches.call_tool

    async def slow(base_url, server_name, tool_name, arguments, **kwargs):
        result = await real_call(base_url, server_name, tool_name, arguments, **kwargs)
        in_tool.set()
        await asyncio.sleep(60)
        return result

    p1, p2, _ = patches(w, router, alpha, Loop(calls=5), dispatches)
    viewer = Viewer()
    with p1, p2, patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=slow):
        start(runner, session_factory, w.user, w.conv.id, viewer)
        await in_tool.wait()
        # While Beta works the prompt names Beta's step (the writers outside the run read it).
        assert (await prompt_row(session_factory, w.conv.id)).chain_step == 1
        assert await runner.stop(TurnAddress(w.conv.id), requested_by=w.user.id) is True
        await finish(runner)
    messages = await _fetch_messages(session_factory, w.conv.id)
    assert [m.chain_step for m in messages[1:]] == [None, 1]
    # The attempt ended: the prompt no longer names a step.
    assert (await prompt_row(session_factory, w.conv.id)).chain_step is None

    # The employee deselects Beta, then presses Retry.
    async with session_factory() as s:
        await s.execute(
            delete(ConversationPersona).where(
                ConversationPersona.conversation_id == w.conv.id,
                ConversationPersona.persona_id == w.beta.id,
            )
        )
        await s.commit()
    retry_viewer = Viewer()
    q1, q2, q3 = patches(w, router, alpha, Loop(calls=0), Dispatches())
    with q1, q2, q3:
        start(
            runner,
            session_factory,
            w.user,
            w.conv.id,
            retry_viewer,
            {"message": "", "conversation_id": str(w.conv.id), "retry_of": str(messages[0].id)},
        )
        await until(lambda: retry_viewer.of_type("chain_done") != [])
        await finish(runner)
    # Nobody answered the request again: Alpha was not asked, no bubble was added.
    assert alpha.runs == 1 and retry_viewer.of_type("response") == []
    messages = await _fetch_messages(session_factory, w.conv.id)
    assert [m.chain_step for m in messages[1:]] == [None, 1, 1]
    assert messages[3].chain_persona_id is None
    async with session_factory() as s:
        prompt = await prompt_row(session_factory, w.conv.id)
        from backend.services._conversations_persistence import retry_eligibility

        assert (await retry_eligibility(s, w.conv.id, prompt)).allowed is False
