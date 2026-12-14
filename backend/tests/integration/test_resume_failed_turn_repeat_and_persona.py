"""Continue a failed turn, on the real engine:

- the writes a failed run dispatched travel with its stored set;
- a built-in tool whose arguments are redacted is still caught as a repeat after
  Continue, from a digest of the RAW arguments, and its replayed call is marked
  redacted;
- a resume refuses when the RESUMED persona itself does not offer the invoked
  skill, though another selected persona does;
- ``read_more`` hints are removed from a stored result wherever it is seeded.
"""

from __future__ import annotations

import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.groups.base import (
    PersonaSubagent,
    TurnWrites,
    resume_state_of,
    turn_dispatched_writes,
)
from backend.agents.resume import REDACTED_ARGUMENTS_NOTE, ResumedCall, ResumeState, TurnGathered
from backend.agents.resume import turn_gathered as turn_gathered_var
from backend.agents.supervisor import RBACDeniedError
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.db.models.configuration import Skill
from backend.environments.context import OutputCollector, output_collector
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    conversation_selecting,
    make_persona,
    offer_skill,
)
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_builtin_tools import _CSV
from backend.tests.integration.test_builtin_tools import _world as _builtin_world
from backend.tests.integration.test_persona_routing import _trace_events
from backend.tests.integration.test_repeat_call_guard import _READ, _WRITE
from backend.tests.integration.test_resume_failed_turn_engine import (
    PROMPT,
    _Mcp,
    _Model,
    _supervisor_run,
    _world_and_conversation,
)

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


# --- the writes travel with the stored set ----------------------------------------


@pytest.mark.asyncio
async def test_resume_state_of_carries_the_turns_writes_through_json(db):
    w, _persona, conv = await _world_and_conversation(db, {"transfer": _WRITE})
    writes = TurnWrites()
    holder = TurnGathered()
    wtoken = turn_dispatched_writes.set(writes)
    gtoken = turn_gathered_var.set(holder)
    try:
        with pytest.raises(RuntimeError, match="provider exploded"):
            await _supervisor_run(
                db,
                w,
                conv.id,
                _Model([("transfer", {"amount": 5})], fail=RuntimeError("provider exploded")),
                _Mcp(),
            )
    finally:
        turn_gathered_var.reset(gtoken)
        turn_dispatched_writes.reset(wtoken)
    state = resume_state_of(holder, writes)
    assert state is not None
    assert [x.label for x in state.writes] == [f"transfer ({w.server.display_name})"]
    assert ResumeState.loads(state.dumps()) == state
    # A seeded record reports them and does not duplicate a repeat.
    fresh = TurnWrites()
    fresh.seed(state.writes)
    fresh.record(w.server.id, "transfer", w.server.display_name)
    assert fresh.labels == [f"transfer ({w.server.display_name})"]


# --- redacted built-in arguments ---------------------------------------------------


def _fail_after_download():
    n = [0]

    def fn(messages, info: AgentInfo) -> ModelResponse:
        n[0] += 1
        if n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="download_file", args=_CSV)])
        raise RuntimeError("provider exploded")

    return FunctionModel(fn)


async def _run_builtin(db, w, model, *, resume=None, holder=None):
    collector = OutputCollector()

    async def _resolve(model_id, _db):
        return model

    token = turn_gathered_var.set(holder) if holder is not None else None
    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            output_collector(collector),
        ):
            result = await PersonaSubagent(w.persona.id, None).run(
                user_id=w.user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                message=PROMPT,
                db=db,
                resume=resume,
            )
    finally:
        if token is not None:
            turn_gathered_var.reset(token)
    return result, collector


@pytest.mark.asyncio
async def test_a_redacted_builtin_call_is_a_repeat_after_continue(db):
    w = await _builtin_world(db)
    holder = TurnGathered(persona_id=w.persona.id)
    holder_calls_model = _fail_after_download()
    with pytest.raises(RuntimeError, match="provider exploded"):
        await _run_builtin(db, w, holder_calls_model, holder=holder)
    state = resume_state_of(holder)
    assert state is not None
    [stored] = state.calls
    # The stored arguments are the redacted form: no content, a digest of the raw.
    assert "content" not in stored.arguments and stored.arguments_redacted is True
    assert stored.repeat_digest is not None and len(stored.repeat_digest) == 64
    assert _CSV["content"] not in state.dumps()

    seen: list = []

    def fn(messages, info: AgentInfo) -> ModelResponse:
        seen.append(list(messages))
        if len(seen) == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="download_file", args=_CSV)])
        return ModelResponse(parts=[TextPart(content="Done.")])

    _result, collector = await _run_builtin(db, w, FunctionModel(fn), resume=state)
    # The file is not delivered a second time: the repeat was caught.
    assert collector.files == []
    [replayed_return] = [p for m in seen[0] for p in m.parts if isinstance(p, ToolReturnPart)]
    assert replayed_return.content["note"] == REDACTED_ARGUMENTS_NOTE
    assert replayed_return.content["result"]["status"] == "delivered"
    [replayed_call] = [p for m in seen[0] for p in m.parts if isinstance(p, ToolCallPart)]
    assert "content" not in replayed_call.args


def test_a_stored_call_without_a_digest_still_loads():
    call = ResumedCall(
        tool_name="t",
        tool_call_id="c",
        mcp_server_id=uuid.uuid4(),
        mcp_server_name="S",
        skill_name=None,
        mcp_tool="t",
        arguments={"a": 1},
        result={"ok": 1},
    )
    raw = call.to_json()
    del raw["repeat_digest"], raw["arguments_redacted"]
    loaded = ResumedCall.from_json(raw)
    assert loaded.repeat_digest is None and loaded.arguments_redacted is False


# --- read_more hints --------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_more_hints_are_removed_from_a_seeded_repeat_result(db):
    w, persona, conv = await _world_and_conversation(db, {"get_balance": _READ})
    cut = "head…[3.0 KB cut — call read_more with call=c1 to see the rest]…tail"
    stored = ResumedCall(
        tool_name="get_balance",
        tool_call_id="call_0",
        mcp_server_id=w.server.id,
        mcp_server_name=w.server.display_name,
        skill_name=None,
        mcp_tool="get_balance",
        arguments={"id": 1},
        result=cut,
    )
    state = ResumeState(persona_id=persona.id, skill_id=None, calls_made=1, calls=(stored,))
    model = _Model([("get_balance", {"id": 1})], answer="ok")
    await _supervisor_run(db, w, conv.id, model, _Mcp(), resume=state)
    [ret] = [p for p in model.seen[1][-1].parts if isinstance(p, ToolReturnPart)]
    assert "You already called" in str(ret.content)
    assert "read_more" not in str(ret.content)


# --- the resumed persona itself must offer the skill -------------------------------


@pytest.mark.asyncio
async def test_a_resume_is_refused_when_only_another_persona_offers_the_skill(db):
    w, persona, _ = await _world_and_conversation(db, {"get_balance": _READ})
    other = await make_persona(db, model_id=w.model.id, name=f"other-{uuid.uuid4().hex[:8]}")
    await attach_server(db, other.id, w.server.id, None)
    await connect(db, w.user.id, other.id)
    skill = Skill(name=f"sk-{uuid.uuid4().hex[:8]}", display_name="Skill", enabled=True)
    db.add(skill)
    await db.flush()
    await offer_skill(db, other.id, skill.id)
    conv = await conversation_selecting(db, w.user.id, persona.id, other.id)
    state = ResumeState(
        persona_id=persona.id,
        skill_id=skill.id,
        calls_made=1,
        calls=(
            ResumedCall(
                tool_name="get_balance",
                tool_call_id="c0",
                mcp_server_id=w.server.id,
                mcp_server_name=w.server.display_name,
                skill_name=None,
                mcp_tool="get_balance",
                arguments={},
                result={"ok": 1},
            ),
        ),
    )
    audit_id = uuid.uuid4()
    with pytest.raises(RBACDeniedError):
        await _supervisor_run(
            db,
            w,
            conv.id,
            _Model([]),
            _Mcp(),
            resume=state,
            skill_id=skill.id,
            audit_event_id=audit_id,
        )
    assert TraceEventType.RBAC_DENIED.value in [
        e.event_type for e in await _trace_events(db, audit_id)
    ]
