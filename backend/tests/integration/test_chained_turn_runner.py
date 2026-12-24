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
    with p1, p2, p3:
        start(runner, session_factory, w.user, w.conv.id, viewer)
        await until(lambda: viewer.of_type("tool_limit_prompt") != [])
        await idle(runner)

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
