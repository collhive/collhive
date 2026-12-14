"""The persona hard tool-call limit is optional (NULL = off =
unlimited) and automation steps have their own limit, end to end through the
real tool loop. The world and helpers are ``test_tool_call_limits``'s.

Its own module: ``test_tool_call_limits`` ends with a test that COMMITS its
world, which a later test building the same persona names would collide with.
"""

from __future__ import annotations

import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.supervisor import Supervisor
from backend.agents.tool_limits import ToolCallBudget, ToolCallLimits
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    ToolErrorPolicy,
)
from backend.mcp_client.client import McpCallError
from backend.tests.fixtures.persona_access import conversation_selecting
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_persona_consult import (
    _build_world,
    _drain_background_tasks,
    _trace_events,
)
from backend.tests.integration.test_tool_call_limits import (
    STEP_LIMIT,
    _asker,
    _Dispatched,
    _paused,
    _summary_stream,
)
from backend.tests.integration.test_tool_error_policy import _set_tool_error_policy

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


# Past the old settable maximum (50) AND pydantic-ai's own default
# `request_limit` (50): an unlimited loop must not stop at either.
MANY_CALLS = 60


def _calls_then_done(n_calls: int, tool_name: str = "sales-skill"):
    """A model that makes *n_calls* tool calls (new arguments each, so the
    repeat-call guard never ends the loop) and then answers."""
    n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n[0] += 1
        if n[0] <= n_calls:
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args={"n": n[0]})])
        return ModelResponse(parts=[TextPart("all done")])

    return model_fn


async def _run_scripted(db, w, model_fn, *, budget: ToolCallBudget | None):
    dispatched = _Dispatched()
    audit_event_id = uuid.uuid4()

    async def _resolve(model_id, _db):
        return FunctionModel(model_fn, stream_function=_summary_stream)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=dispatched.fn),
    ):
        result = await w.outer().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="keep going",
            db=db,
            budget=budget,
        )
    await _drain_background_tasks()
    return result, dispatched, audit_event_id


@pytest.mark.asyncio
async def test_with_no_hard_limit_a_turn_goes_past_the_old_caps(db):
    """hard off: 60 tool calls run to completion — past the old maximum (50)
    and past pydantic-ai's default ``request_limit`` (50), neither of which
    may silently cap an unlimited answer — and the answer is the model's own."""
    w = await _build_world(db)

    result, dispatched, _ = await _run_scripted(
        db, w, _calls_then_done(MANY_CALLS), budget=ToolCallBudget(ToolCallLimits(hard=None))
    )

    assert len(dispatched.calls) == MANY_CALLS
    assert result.stopped_early is False
    assert result.final_text == "all done"


@pytest.mark.asyncio
async def test_a_soft_limit_alone_pauses_once_and_continue_runs_unlimited(db):
    """hard off / soft 5: the employee is asked once (the prompt carries no
    hard limit) and, on Continue, the answer goes on with no limit at all."""
    w = await _build_world(db)
    asked: list[tuple[int, int, int | None]] = []
    budget = ToolCallBudget(ToolCallLimits(hard=None, soft=5), ask=_asker(True, asked))

    result, dispatched, audit_event_id = await _run_scripted(
        db, w, _calls_then_done(MANY_CALLS), budget=budget
    )

    assert asked == [(5, 5, None)]
    assert len(dispatched.calls) == MANY_CALLS
    assert result.stopped_early is False
    [paused] = _paused(await _trace_events(db, audit_event_id))
    assert (paused["outcome"], paused["hard_limit"]) == ("continue", None)


@pytest.mark.asyncio
async def test_a_soft_limit_alone_stop_ends_the_answer(db):
    w = await _build_world(db)
    asked: list[tuple[int, int, int | None]] = []
    budget = ToolCallBudget(ToolCallLimits(hard=None, soft=2), ask=_asker(False, asked))

    result, dispatched, _ = await _run_scripted(db, w, _calls_then_done(MANY_CALLS), budget=budget)

    assert asked == [(2, 2, None)]
    assert len(dispatched.calls) == 2
    assert (result.stopped_early, result.stopped_by) == (True, "stop")


@pytest.mark.asyncio
async def test_the_supervisor_runs_unlimited_when_every_selected_persona_has_it_off(db):
    """Both selected personas have the hard limit off (the new default): the
    turn is unlimited, and no `step_limit_reached` row is written."""
    w = await _build_world(db)
    w.persona_a.tool_call_hard_limit = None
    w.persona_b.tool_call_hard_limit = None
    await db.flush()
    conversation = await conversation_selecting(db, w.user.id, w.persona_a.id, w.persona_b.id)

    async def _resolve(model_id, _db):
        return FunctionModel(_calls_then_done(MANY_CALLS), stream_function=_summary_stream)

    dispatched = _Dispatched()
    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.supervisor.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=dispatched.fn),
    ):
        result = await Supervisor().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="keep going",
            db=db,
            conversation_id=conversation.id,
            skill_id=w.skill_a.id,
        )
    await _drain_background_tasks()

    assert len(dispatched.calls) == MANY_CALLS
    assert result.response == "all done"
    events = await _trace_events(db, audit_event_id)
    assert [e for e in events if e.event_type == STEP_LIMIT] == []


@pytest.mark.asyncio
async def test_an_automation_step_uses_the_automation_limit_not_the_chat_one(db):
    """Chat hard limit off, automation limit 3: a budget-less run (an
    automation step) stops at 3 — the chat setting is never consulted."""
    w = await _build_world(db)
    w.persona_a.tool_call_hard_limit = None
    w.persona_a.automation_tool_call_hard_limit = 3
    await db.flush()

    result, dispatched, _ = await _run_scripted(db, w, _calls_then_done(10), budget=None)

    assert len(dispatched.calls) == 3
    assert (result.stopped_by, result.tool_call_limit) == ("limit", 3)


@pytest.mark.asyncio
async def test_an_automation_step_is_not_stopped_by_the_chat_limit(db):
    """Chat hard limit 3, automation limit off: the step makes all 10 calls."""
    w = await _build_world(db)
    w.persona_a.tool_call_hard_limit = 3
    w.persona_a.automation_tool_call_hard_limit = None
    await db.flush()

    result, dispatched, _ = await _run_scripted(db, w, _calls_then_done(10), budget=None)

    assert len(dispatched.calls) == 10
    assert result.stopped_early is False
    assert result.final_text == "all done"


@pytest.mark.asyncio
async def test_an_automation_step_with_the_limit_off_goes_past_the_old_caps(db):
    w = await _build_world(db)
    w.persona_a.automation_tool_call_hard_limit = None
    await db.flush()

    result, dispatched, _ = await _run_scripted(db, w, _calls_then_done(MANY_CALLS), budget=None)

    assert len(dispatched.calls) == MANY_CALLS
    assert result.stopped_early is False


# ---------------------------------------------------------------------------
# Failed tool calls in a row are bounded per persona
# (`personas.tool_failure_retry_limit`), with or without a hard limit.
# ---------------------------------------------------------------------------


class _Flaky:
    """Dispatch that fails or succeeds by a script of booleans (True = fail),
    then keeps failing when the script runs out."""

    def __init__(self, script: list[bool] | None = None) -> None:
        self.script = script
        self.dispatches = 0

        async def fn(*args, **kwargs) -> str:
            i = self.dispatches
            self.dispatches += 1
            fails = True if self.script is None or i >= len(self.script) else self.script[i]
            if fails:
                raise McpCallError(f"upstream boom {i}")
            return "tool result"

        self.fn = fn


class _CountingModel:
    """Calls the tool with new arguments each request (the repeat-call guard
    never fires), up to *n_calls* requests, then answers; counts requests."""

    def __init__(self, n_calls: int) -> None:
        self.requests = 0
        self.n_calls = n_calls

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.requests += 1
        if self.requests <= self.n_calls:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="sales-skill", args={"n": self.requests})]
            )
        return ModelResponse(parts=[TextPart("all done")])


async def _run_flaky(db, w, model: _CountingModel, flaky: _Flaky, *, budget):
    async def _resolve(model_id, _db):
        return FunctionModel(model, stream_function=_summary_stream)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=flaky.fn),
    ):
        try:
            return await w.outer().run(
                user_id=w.user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                message="keep going",
                db=db,
                budget=budget,
            )
        finally:
            await _drain_background_tasks()


@pytest.mark.asyncio
async def test_unlimited_hard_limit_still_stops_after_the_failure_limit_with_the_tools_own_error(
    db,
):
    """Hard limit off, a tool that always fails, limit 3 —
    exactly 3 failed dispatches, then the tool's own `McpCallError` (what chat
    maps to `tool_error`, never `internal_error`), and the model is asked
    exactly 3 times (not an engine-ceiling crash, not a runaway)."""
    w = await _build_world(db)
    await _set_tool_error_policy(db, ToolErrorPolicy.RETRY_ALL)
    model, flaky = _CountingModel(1000), _Flaky()
    budget = ToolCallBudget(ToolCallLimits(hard=None, failure_limit=3))

    with pytest.raises(McpCallError, match="upstream boom 2"):
        await _run_flaky(db, w, model, flaky, budget=budget)

    assert flaky.dispatches == 3
    assert model.requests == 3


@pytest.mark.asyncio
async def test_a_success_resets_the_failures_in_a_row_count(db):
    """limit 3: fail, fail, ok, fail, fail, ok, ok — never 3 in a row, so the
    answer completes (7 dispatches, a success between each pair of streaks)."""
    w = await _build_world(db)
    await _set_tool_error_policy(db, ToolErrorPolicy.RETRY_ALL)
    model = _CountingModel(7)
    flaky = _Flaky([True, True, False, True, True, False, False])
    budget = ToolCallBudget(ToolCallLimits(hard=None, failure_limit=3))

    result = await _run_flaky(db, w, model, flaky, budget=budget)

    assert flaky.dispatches == 7
    assert result.stopped_early is False
    assert result.final_text == "all done"


@pytest.mark.asyncio
async def test_the_streak_restarts_only_on_a_success(db):
    """Failures count in a row across the whole answer: three failures of one
    tool end it at limit 3 even though the model alternates arguments."""
    w = await _build_world(db)
    await _set_tool_error_policy(db, ToolErrorPolicy.RETRY_ALL)
    model, flaky = _CountingModel(1000), _Flaky([True, True, False, True, True, True])
    budget = ToolCallBudget(ToolCallLimits(hard=None, failure_limit=3))

    with pytest.raises(McpCallError):
        await _run_flaky(db, w, model, flaky, budget=budget)

    # fail fail ok | fail fail fail -> stops at the 6th dispatch.
    assert flaky.dispatches == 6


@pytest.mark.asyncio
async def test_a_hard_limit_below_the_failure_limit_stops_first(db):
    """hard 2, failure limit 5, always failing: the hard limit's own bound
    ends the answer at 2 dispatches, with the same tool error."""
    w = await _build_world(db)
    await _set_tool_error_policy(db, ToolErrorPolicy.RETRY_ALL)
    model, flaky = _CountingModel(1000), _Flaky()
    budget = ToolCallBudget(ToolCallLimits(hard=2, failure_limit=5))

    with pytest.raises(McpCallError):
        await _run_flaky(db, w, model, flaky, budget=budget)

    assert flaky.dispatches == 2


@pytest.mark.asyncio
async def test_a_failure_limit_of_one_stops_at_the_first_failure(db):
    w = await _build_world(db)
    await _set_tool_error_policy(db, ToolErrorPolicy.RETRY_ALL)
    model, flaky = _CountingModel(1000), _Flaky()

    with pytest.raises(McpCallError):
        await _run_flaky(
            db, w, model, flaky, budget=ToolCallBudget(ToolCallLimits(hard=None, failure_limit=1))
        )

    assert (flaky.dispatches, model.requests) == (1, 1)


@pytest.mark.asyncio
async def test_an_automation_step_uses_the_run_personas_failure_limit(db):
    """A budget-less run (an automation step) reads the persona's own
    `tool_failure_retry_limit`, with the automation hard limit off."""
    w = await _build_world(db)
    await _set_tool_error_policy(db, ToolErrorPolicy.RETRY_ALL)
    w.persona_a.automation_tool_call_hard_limit = None
    w.persona_a.tool_failure_retry_limit = 4
    await db.flush()
    model, flaky = _CountingModel(1000), _Flaky()

    with pytest.raises(McpCallError):
        await _run_flaky(db, w, model, flaky, budget=None)

    assert flaky.dispatches == 4
    assert model.requests == 4


@pytest.mark.asyncio
async def test_the_default_failure_limit_is_ten(db):
    w = await _build_world(db)
    await _set_tool_error_policy(db, ToolErrorPolicy.RETRY_ALL)
    assert w.persona_a.tool_failure_retry_limit == 10
    w.persona_a.automation_tool_call_hard_limit = None
    await db.flush()
    model, flaky = _CountingModel(1000), _Flaky()

    with pytest.raises(McpCallError):
        await _run_flaky(db, w, model, flaky, budget=None)

    assert flaky.dispatches == 10
