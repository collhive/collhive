"""Continuing a failed turn from where it stopped, in the engine.

Drives the REAL ``Supervisor.run`` / ``PersonaSubagent`` tool loop on a
pydantic-ai ``FunctionModel`` (only ``resolve_model`` and the MCP transport are
faked), in the rolled-back ``db`` world of ``test_repeat_call_guard.py``:

- a run that fails after N tool calls leaves them (``turn_gathered``) as a
  ``ResumeState``;
- ``Supervisor.run(resume=...)`` replays them as real tool call / return
  messages and dispatches none again, lets the model call more, and ends in an
  answer;
- the stored calls count toward the answer's hard limit, seed the repeat-call
  guard, and every NEW call still goes through the access chokepoint.

The chat endpoint's side (storing the set encrypted, the frame, the read API,
the refusals) is ``test_resume_failed_turn_chat.py``.
"""

from __future__ import annotations

import os
import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.groups.base import PersonaSubagent, resume_state_of
from backend.agents.resume import ResumeState, TurnGathered, turn_gathered
from backend.agents.supervisor import RBACDeniedError, Supervisor
from backend.agents.tool_limits import ToolCallBudget
from backend.constants import RESUME_TURN_INSTRUCTION
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.tests.fixtures.persona_access import connect, conversation_selecting, make_persona
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_persona_routing import (
    _deny_tool,
    _disconnect,
    _forbidden_supervisor,
    _trace_events,
)
from backend.tests.integration.test_repeat_call_guard import _READ, _WRITE, _world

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


PROMPT = "move 5 units from shelf A to shelf B and tell me the counts"


class _Mcp:
    """The MCP transport: records every dispatch."""

    def __init__(self, big: bool = False) -> None:
        self.dispatched: list[tuple[str, dict[str, Any]]] = []
        self.big = big

    async def call(self, base_url, server_name, tool_name, arguments, **kwargs) -> Any:
        self.dispatched.append((tool_name, dict(arguments)))
        if self.big:
            return {"rows": ["x" * 1000 for _ in range(60)]}
        return {"tool": tool_name, "args": dict(arguments), "n": len(self.dispatched)}


class _Model:
    """One tool loop's model: makes the scripted calls in order (one per
    request), then either answers or raises *fail*. Keeps every message list
    the loop's model was given."""

    def __init__(
        self,
        calls: list[tuple[str, dict[str, Any]]],
        *,
        fail: BaseException | None = None,
        answer: str = "Done.",
    ) -> None:
        self.calls = list(calls)
        self.fail = fail
        self.answer = answer
        self.seen: list[list[ModelMessage]] = []

    def model(self) -> FunctionModel:
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content=self.answer)])
            self.seen.append(list(messages))
            n = len(self.seen) - 1
            if n < len(self.calls):
                name, args = self.calls[n]
                return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)])
            if self.fail is not None:
                raise self.fail
            return ModelResponse(parts=[TextPart(content=self.answer)])

        return FunctionModel(fn)


async def _supervisor_run(db, w, conversation_id, model: _Model, mcp: _Mcp, **kwargs):
    async def _resolve(model_id, _db):
        return model.model()

    audit_event_id = kwargs.pop("audit_event_id", uuid.uuid4())
    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
    ):
        return await Supervisor().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=1,
            message=kwargs.pop("message", PROMPT),
            db=db,
            conversation_id=conversation_id,
            **kwargs,
        )


async def _fail_after_calls_on(db, w, conversation_id, persona_id, calls):
    """``_fail_after_calls`` for a conversation of two personas: the first
    attempt's persona is named by its skill-less ``resume`` stand-in (a
    two-persona turn would call the Supervisor's routing model)."""
    holder = TurnGathered()
    token = turn_gathered.set(holder)
    mcp = _Mcp()

    async def _resolve(model_id, _db):
        return _Model(calls, fail=RuntimeError("provider exploded")).model()

    try:
        holder.persona_id = persona_id
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
            pytest.raises(RuntimeError, match="provider exploded"),
        ):
            await PersonaSubagent(persona_id).run(
                user_id=w.user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                message=PROMPT,
                db=db,
            )
    finally:
        turn_gathered.reset(token)
    state = resume_state_of(holder)
    assert state is not None
    return state, mcp


async def _fail_after_calls(db, w, conversation_id, calls, *, mcp: _Mcp | None = None):
    """A first attempt that makes *calls* and then fails with an unexpected
    error; returns what the failed turn leaves for a resume."""
    mcp = mcp or _Mcp()
    holder = TurnGathered()
    token = turn_gathered.set(holder)
    try:
        with pytest.raises(RuntimeError, match="provider exploded"):
            await _supervisor_run(
                db,
                w,
                conversation_id,
                _Model(calls, fail=RuntimeError("provider exploded")),
                mcp,
            )
    finally:
        turn_gathered.reset(token)
    state = resume_state_of(holder)
    assert state is not None
    return state, mcp


def _parts(messages: list[ModelMessage]) -> list[tuple[str, str]]:
    """(kind, detail) of every part the model was given, in order."""
    out: list[tuple[str, str]] = []
    for m in messages:
        for p in m.parts:
            if isinstance(p, UserPromptPart):
                out.append(("user", str(p.content)))
            elif isinstance(p, ToolCallPart):
                out.append(("call", f"{p.tool_name}:{p.args}:{p.tool_call_id}"))
            elif isinstance(p, ToolReturnPart):
                out.append(("return", f"{p.tool_name}:{p.tool_call_id}"))
            elif isinstance(p, TextPart):
                out.append(("text", p.content))
    return out


async def _world_and_conversation(db, tools):
    w, persona = await _world(db, tools)
    conversation = await conversation_selecting(db, w.user.id, persona.id)
    return w, persona, conversation


# --- what a failed turn leaves ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_run_leaves_its_persona_skill_and_calls(db):
    w, persona, conv = await _world_and_conversation(
        db, {"list_items": _READ, "get_balance": _READ}
    )
    state, mcp = await _fail_after_calls(
        db, w, conv.id, [("list_items", {}), ("get_balance", {"id": 1})]
    )
    assert mcp.dispatched == [("list_items", {}), ("get_balance", {"id": 1})]
    assert state.persona_id == persona.id
    assert state.skill_id is None
    assert state.calls_made == 2
    assert [(c.tool_name, c.arguments) for c in state.calls] == [
        ("list_items", {}),
        ("get_balance", {"id": 1}),
    ]
    # The ids the engine gave the calls, so the replay pairs each return.
    assert all(c.tool_call_id for c in state.calls)
    # What the model was sent: the result as it came back.
    assert state.calls[1].result == {"tool": "get_balance", "args": {"id": 1}, "n": 2}
    assert ResumeState.loads(state.dumps()) == state


@pytest.mark.asyncio
async def test_a_cut_result_is_kept_as_the_model_saw_it_not_in_full(db):
    w, _persona, conv = await _world_and_conversation(db, {"list_items": _READ})
    state, _mcp = await _fail_after_calls(db, w, conv.id, [("list_items", {})], mcp=_Mcp(big=True))
    [call] = state.calls
    full_chars = 60 * 1000
    stored = state.dumps()
    assert len(stored) < full_chars  # the 60 KB result is not what is kept
    # What is kept is the shortened version the model was sent.
    assert "more items" in str(call.result)


@pytest.mark.asyncio
async def test_a_run_that_made_no_call_leaves_nothing_to_resume(db):
    w, _persona, conv = await _world_and_conversation(db, {"list_items": _READ})
    holder = TurnGathered()
    token = turn_gathered.set(holder)
    try:
        with pytest.raises(RuntimeError):
            await _supervisor_run(
                db, w, conv.id, _Model([], fail=RuntimeError("provider exploded")), _Mcp()
            )
    finally:
        turn_gathered.reset(token)
    assert resume_state_of(holder) is None


# --- the resume ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_resume_replays_the_calls_without_dispatching_them_and_carries_on(db):
    w, persona, conv = await _world_and_conversation(
        db, {"list_items": _READ, "get_balance": _READ, "transfer": _WRITE}
    )
    state, first_mcp = await _fail_after_calls(
        db, w, conv.id, [("list_items", {}), ("get_balance", {"id": 1})]
    )
    assert len(first_mcp.dispatched) == 2

    mcp = _Mcp()
    model = _Model([("transfer", {"amount": 5})], answer="Moved 5. Checking 95, Savings 105.")
    audit_event_id = uuid.uuid4()
    result = await _supervisor_run(
        db, w, conv.id, model, mcp, resume=state, audit_event_id=audit_event_id
    )

    # No stored call was dispatched again; the one new call was.
    assert mcp.dispatched == [("transfer", {"amount": 5})]
    assert result.response == "Moved 5. Checking 95, Savings 105."
    assert result.persona_id == persona.id

    # The model's first request of the resumed run: the history, the prompt as
    # first sent, each call with its return (paired by id), then the carry-on.
    ids = [c.tool_call_id for c in state.calls]
    kinds = _parts(model.seen[0])
    assert kinds[0] == ("user", PROMPT)
    assert kinds[1:5] == [
        ("call", f"list_items:{{}}:{ids[0]}"),
        ("return", f"list_items:{ids[0]}"),
        ("call", f"get_balance:{{'id': 1}}:{ids[1]}"),
        ("return", f"get_balance:{ids[1]}"),
    ]
    assert kinds[5] == ("user", RESUME_TURN_INSTRUCTION)

    # The trace opens with `turn_resumed` and the routing row of the same persona.
    events = await _trace_events(db, audit_event_id)
    types = [e.event_type for e in events]
    assert types[0] == TraceEventType.TURN_RESUMED.value
    assert events[0].payload == {"calls": 2, "persona_id": str(persona.id)}
    # Only the new call was dispatched through the traced dispatch path.
    assert types.count(TraceEventType.TOOL_CALLED.value) == 1
    assert TraceEventType.TURN_RESUMED.value not in types[1:]


@pytest.mark.asyncio
async def test_a_resume_that_fails_again_leaves_the_combined_set(db):
    w, _persona, conv = await _world_and_conversation(
        db, {"list_items": _READ, "get_balance": _READ, "transfer": _WRITE}
    )
    state, _ = await _fail_after_calls(db, w, conv.id, [("list_items", {})])

    holder = TurnGathered()
    token = turn_gathered.set(holder)
    mcp = _Mcp()
    try:
        with pytest.raises(RuntimeError, match="again"):
            await _supervisor_run(
                db,
                w,
                conv.id,
                _Model([("transfer", {"amount": 5})], fail=RuntimeError("again")),
                mcp,
                resume=state,
            )
    finally:
        turn_gathered.reset(token)
    combined = resume_state_of(holder)
    assert combined is not None
    assert mcp.dispatched == [("transfer", {"amount": 5})]
    assert [c.tool_name for c in combined.calls] == ["list_items", "transfer"]
    assert combined.calls_made == 2
    # The earlier call keeps its stored id and result.
    assert combined.calls[0] == state.calls[0]


@pytest.mark.asyncio
async def test_a_resume_runs_as_the_attempts_own_persona_and_skill_ignoring_the_frame(db):
    w, persona, conv = await _world_and_conversation(db, {"list_items": _READ})
    state, _ = await _fail_after_calls(db, w, conv.id, [("list_items", {})])
    # A skill id on the frame is overridden by the attempt's own (none).
    result = await _supervisor_run(
        db, w, conv.id, _Model([]), _Mcp(), resume=state, skill_id=uuid.uuid4()
    )
    assert result.persona_id == persona.id


# --- the budgets and the repeat guard ---------------------------------------------------------


@pytest.mark.asyncio
async def test_the_stored_calls_count_toward_the_hard_limit(db):
    """Two calls were made; with a hard limit of 3 only ONE new call is allowed
    on the resume - repeated Continues cannot get around the limit."""
    w, persona, conv = await _world_and_conversation(
        db, {"list_items": _READ, "get_balance": _READ, "transfer": _WRITE}
    )
    state, _ = await _fail_after_calls(
        db, w, conv.id, [("list_items", {}), ("get_balance", {"id": 1})]
    )
    mcp = _Mcp()
    model = _Model(
        [("transfer", {"amount": 1}), ("transfer", {"amount": 2}), ("transfer", {"amount": 3})]
    )

    async def _resolve(model_id, _db):
        return model.model()

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
    ):
        result = await PersonaSubagent(persona.id).run(
            user_id=w.user.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message=PROMPT,
            db=db,
            budget=ToolCallBudget.hard_only(3),
            resume=state,
        )
    assert mcp.dispatched == [("transfer", {"amount": 1})]
    assert result.stopped_early is True
    assert result.tool_call_limit == 3
    # Two stored calls and one new one.
    assert len(result.calls) == 3


@pytest.mark.asyncio
async def test_a_stored_read_call_repeated_is_replayed_not_dispatched(db):
    w, _persona, conv = await _world_and_conversation(db, {"get_balance": _READ})
    state, _ = await _fail_after_calls(db, w, conv.id, [("get_balance", {"id": 1})])
    mcp = _Mcp()
    model = _Model([("get_balance", {"id": 1})], answer="Balance is 100.")
    result = await _supervisor_run(db, w, conv.id, model, mcp, resume=state)
    assert mcp.dispatched == []
    assert result.response == "Balance is 100."
    # The repeat was answered with the earlier result, noted as a repeat.
    last = model.seen[1][-1]
    [ret] = [p for p in last.parts if isinstance(p, ToolReturnPart)]
    assert str(ret.content).startswith("You already called `get_balance`")


@pytest.mark.asyncio
async def test_a_stored_write_repeated_is_refused_not_dispatched(db):
    w, _persona, conv = await _world_and_conversation(db, {"transfer": _WRITE})
    state, first = await _fail_after_calls(db, w, conv.id, [("transfer", {"amount": 5})])
    assert len(first.dispatched) == 1
    mcp = _Mcp()
    model = _Model([("transfer", {"amount": 5})], answer="It was already moved.")
    await _supervisor_run(db, w, conv.id, model, mcp, resume=state)
    assert mcp.dispatched == []
    [ret] = [p for p in model.seen[1][-1].parts if isinstance(p, ToolReturnPart)]
    assert "NOT repeated" in str(ret.content)


# --- access ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_persona_the_employee_no_longer_reaches_refuses_the_resume(db):
    """The attempt's persona dropped out of the live selection (the employee
    was disconnected from it) while another persona is still selected: the
    resume is refused, not re-routed to the other one."""
    w, persona, _conv = await _world_and_conversation(db, {"list_items": _READ})
    other = await make_persona(db, model_id=w.model.id, name=f"other-{uuid.uuid4().hex[:8]}")
    await connect(db, w.user.id, other.id)
    conv = await conversation_selecting(db, w.user.id, persona.id, other.id)
    state, _ = await _fail_after_calls_on(db, w, conv.id, persona.id, [("list_items", {})])
    await _disconnect(db, w.user.id, persona.id)
    mcp = _Mcp()
    with pytest.raises(RBACDeniedError):
        await _supervisor_run(db, w, conv.id, _Model([]), mcp, resume=state)
    assert mcp.dispatched == []


@pytest.mark.asyncio
async def test_a_tool_denied_since_is_not_dispatched_on_the_resume(db):
    w, _persona, conv = await _world_and_conversation(db, {"list_items": _READ, "transfer": _WRITE})
    state, _ = await _fail_after_calls(db, w, conv.id, [("list_items", {})])
    await _deny_tool(db, w.user, w.server.id, "transfer")
    mcp = _Mcp()
    model = _Model([("transfer", {"amount": 5})], answer="I could not move it.")
    await _supervisor_run(db, w, conv.id, model, mcp, resume=state)
    assert mcp.dispatched == []
