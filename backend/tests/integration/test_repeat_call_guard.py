"""The repeat-call guard.

Within one ``PersonaSubagent`` run, a tool call identical to an earlier
SUCCESSFUL one — same MCP server and tool, same arguments after
normalisation — never reaches the MCP server:

  - the 2nd identical call to a read tool is replayed (the earlier result,
    with a note);
  - an identical call to a write tool is refused, never replayed;
  - the 3rd identical call ends the loop: one tools-free call answers from
    the results already gathered (the tools-free answer's shape) — not a "stopped early";
  - each caught repeat emits ``tool_call_deduplicated`` and no
    ``tool_called``/``tool_result``, and still counts toward
    ``DEFAULT_TOOL_CALL_HARD_LIMIT``.

Drives the REAL ``Supervisor.run`` / ``PersonaSubagent`` tool loop on a
pydantic-ai ``FunctionModel``; only ``resolve_model`` and the MCP transport
are mocked.
"""

from __future__ import annotations

import os
import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.groups.base import CONSULT_RELAY_RULE, ConsultTarget, PersonaSubagent
from backend.agents.llm import _text_chunk_cb
from backend.constants import CONSULT_PERSONA_TOOL_NAME
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStepStatus,
    TraceEventType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AuditToolCallStep
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    conversation_selecting,
    make_persona,
    offer_skill,
)
from backend.tests.fixtures.prompt_capture import prompt_of
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_persona_routing import (
    _forbidden_supervisor,
    _make_model,
    _make_provider,
    _make_user,
    _run,
    _trace_events,
    _World,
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


_READ = {"readOnlyHint": True}
_WRITE = {"readOnlyHint": False}


async def _server(
    db: AsyncSession, tools: dict[str, dict | None], display_name: str = "Inventory"
) -> McpServer:
    """A server whose manifest publishes each ``{name: annotations}`` tool
    (``None`` = no annotations: unclassified)."""
    manifest = {
        "tools": [
            {
                "name": name,
                "description": f"{name} tool",
                "inputSchema": {"type": "object"},
                **({"annotations": ann} if ann is not None else {}),
            }
            for name, ann in tools.items()
        ]
    }
    server = McpServer(
        display_name=display_name,
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
        capability_manifest=manifest,
    )
    db.add(server)
    await db.flush()
    return server


async def _world(db: AsyncSession, tools: dict[str, dict | None]):
    """A user connected to a persona that attaches every tool of one server."""
    w = _World()
    w.provider = await _make_provider(db)
    w.model = await _make_model(db, w.provider.id)
    w.server = await _server(db, tools)
    w.user = await _make_user(db)
    persona = await make_persona(db, model_id=w.model.id, name=f"acc-{uuid.uuid4().hex[:8]}")
    await attach_server(db, persona.id, w.server.id, None)
    await connect(db, w.user.id, persona.id)
    return w, persona


class _Script:
    """The run's ``FunctionModel``: inside the tool loop it makes the
    scripted calls in order (one per model request), then answers
    ``loop_answer``; the tools-free final call (no function tools) answers
    ``final_answer``. Records every tool return the loop's model was given
    and the final call's user prompt."""

    def __init__(
        self,
        calls: list[tuple[str, dict[str, Any]]] | None = None,
        *,
        forever: tuple[str, dict[str, Any]] | None = None,
        loop_answer: str = "loop answer",
        final_answer: str = "final answer",
    ) -> None:
        self.calls = list(calls or [])
        self.forever = forever
        self.loop_answer = loop_answer
        self.final_answer = final_answer
        self.loop_requests = 0
        self.tool_returns: list[str] = []
        self.final_prompts: list[str] = []
        self.final_system_prompts: list[str] = []
        self.final_tool_counts: list[int] = []

    def model(self) -> FunctionModel:
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                self.final_tool_counts.append(len(info.function_tools))
                self.final_system_prompts.append(prompt_of(messages))
                last = messages[-1]
                assert isinstance(last, ModelRequest)
                self.final_prompts.append(
                    "\n".join(
                        p.content if isinstance(p.content, str) else str(p.content)
                        for p in last.parts
                        if isinstance(p, UserPromptPart)
                    )
                )
                return ModelResponse(parts=[TextPart(content=self.final_answer)])
            last = messages[-1]
            if isinstance(last, ModelRequest):
                self.tool_returns.extend(
                    str(p.content) for p in last.parts if isinstance(p, ToolReturnPart)
                )
            n = self.loop_requests
            self.loop_requests += 1
            if n < len(self.calls):
                name, args = self.calls[n]
                return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)])
            if self.forever is not None:
                name, args = self.forever
                return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)])
            return ModelResponse(parts=[TextPart(content=self.loop_answer)])

        return FunctionModel(fn)


class _Mcp:
    def __init__(self) -> None:
        self.dispatched: list[tuple[str, dict[str, Any]]] = []

    async def call(self, base_url, server_name, tool_name, arguments, **kwargs) -> Any:
        self.dispatched.append((tool_name, dict(arguments)))
        return {"items": ["Alpha", "Beta"], "n": len(self.dispatched)}


async def _run_subagent(
    db: AsyncSession, w, persona, script: _Script, *, skill_id: uuid.UUID | None = None
):
    mcp = _Mcp()

    async def _resolve(model_id, _db):
        return script.model()

    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
    ):
        result = await PersonaSubagent(persona.id, skill_id).run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="what items do I have?",
            db=db,
        )
    return result, mcp, audit_event_id


async def _steps(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AuditToolCallStep]:
    await drain_pending_writes()
    return list(
        (
            await db.execute(
                select(AuditToolCallStep)
                .where(AuditToolCallStep.audit_tool_call_id == audit_event_id)
                .order_by(AuditToolCallStep.position)
            )
        )
        .scalars()
        .all()
    )


def _dedup_payloads(events) -> list[dict]:
    return [e.payload for e in events if e.event_type == TraceEventType.TOOL_CALL_DEDUPLICATED]


# ---------------------------------------------------------------------------
# A loop: list_items {} called over and over
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_identical_read_call_is_replayed_then_ends_the_loop_with_an_answer(db):
    """The model calls ``list_items {}`` forever. One MCP dispatch; the
    2nd call is replayed with the note; the 3rd ends the loop and ONE
    tools-free call answers from the gathered result. Trace: tool_called /
    tool_result once, then tool_call_deduplicated twice (replayed, then
    ended_loop); no step_limit_reached."""
    w, persona = await _world(db, {"list_items": _READ})
    conversation = await conversation_selecting(db, w.user.id, persona.id)
    script = _Script(forever=("list_items", {}), final_answer="You have Alpha and Beta.")
    mcp = _Mcp()

    async def _resolve(model_id, _db):
        return script.model()

    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
    ):
        result = await _run(
            db, w, conversation.id, message="what items?", audit_event_id=audit_event_id
        )

    assert mcp.dispatched == [("list_items", {})]
    assert result.response == "You have Alpha and Beta."
    assert result.mcp_tool == "list_items"
    # Three loop requests (call, replayed call, loop-ending call), then the
    # tools-free final call.
    assert script.loop_requests == 3
    assert script.final_tool_counts == [0]
    # The model was given the real result, then the replay: note + result.
    assert len(script.tool_returns) == 2
    assert "Alpha" in script.tool_returns[0]
    assert script.tool_returns[1].startswith(
        "You already called `list_items` with these arguments this turn; the result is "
        "below and has not changed."
    )
    assert "Alpha" in script.tool_returns[1]
    # The final call answers from what was gathered.
    assert "what items?" in script.final_prompts[0]
    assert "Beta" in script.final_prompts[0]

    events = await _trace_events(db, audit_event_id)
    types = [e.event_type for e in events]
    assert types.count(TraceEventType.TOOL_CALLED.value) == 1
    assert types.count(TraceEventType.TOOL_RESULT.value) == 1
    assert TraceEventType.STEP_LIMIT_REACHED.value not in types
    base = {
        "persona_name": persona.name,
        "mcp_server": w.server.display_name,
        "mcp_tool": "list_items",
    }
    assert _dedup_payloads(events) == [
        {**base, "repeat": 2, "mutating": False, "action": "replayed"},
        {**base, "repeat": 3, "mutating": False, "action": "ended_loop"},
    ]
    # Both caught repeats come after the one real result.
    first_dedup = types.index(TraceEventType.TOOL_CALL_DEDUPLICATED.value)
    assert types.index(TraceEventType.TOOL_RESULT.value) < first_dedup
    synthesized = [e for e in events if e.event_type == TraceEventType.RESPONSE_SYNTHESIZED.value]
    assert synthesized[0].payload["source"] == "persona_answer"

    # One step row per attempted call, positions contiguous; the repeats
    # were not dispatched.
    steps = await _steps(db, audit_event_id)
    assert [(s.position, s.status) for s in steps] == [
        (0, AuditStepStatus.SUCCESS.value),
        (1, AuditStepStatus.ERROR.value),
        (2, AuditStepStatus.ERROR.value),
    ]
    assert "replayed" in steps[1].response_summary
    assert "loop ended" in steps[2].response_summary


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reordered_keys_count_as_identical(db):
    w, persona = await _world(db, {"get_transactions": _READ})
    script = _Script(
        [
            ("get_transactions", {"account": 1, "range": {"from": "2026-01", "to": "2026-02"}}),
            ("get_transactions", {"range": {"to": "2026-02", "from": "2026-01"}, "account": 1}),
        ]
    )
    result, mcp, audit_event_id = await _run_subagent(db, w, persona, script)

    assert len(mcp.dispatched) == 1
    assert result.final_text == "loop answer"
    assert len(result.calls) == 1
    assert script.tool_returns[1].startswith("You already called `get_transactions`")
    events = await _trace_events(db, audit_event_id)
    assert [p["action"] for p in _dedup_payloads(events)] == ["replayed"]


@pytest.mark.asyncio
async def test_a_different_value_is_not_caught(db):
    """Same tool, same keys, a different value — the model exploring, not
    looping: every call is dispatched."""
    w, persona = await _world(db, {"get_transactions": _READ})
    script = _Script(
        [
            ("get_transactions", {"account": 1, "note": "a b"}),
            ("get_transactions", {"account": 2, "note": "a b"}),
            ("get_transactions", {"account": 1, "note": "a  b"}),
        ]
    )
    result, mcp, audit_event_id = await _run_subagent(db, w, persona, script)

    assert [args for _, args in mcp.dispatched] == [
        {"account": 1, "note": "a b"},
        {"account": 2, "note": "a b"},
        {"account": 1, "note": "a  b"},
    ]
    assert len(result.calls) == 3
    events = await _trace_events(db, audit_event_id)
    assert _dedup_payloads(events) == []


@pytest.mark.asyncio
async def test_different_tools_and_new_arguments_are_unaffected(db):
    w, persona = await _world(db, {"list_items": _READ, "get_balance": _READ})
    script = _Script(
        [
            ("list_items", {}),
            ("get_balance", {}),
            ("get_balance", {"account": 1}),
            ("list_items", {"filter": "open"}),
        ]
    )
    result, mcp, audit_event_id = await _run_subagent(db, w, persona, script)

    assert [name for name, _ in mcp.dispatched] == [
        "list_items",
        "get_balance",
        "get_balance",
        "list_items",
    ]
    assert result.final_text == "loop answer"
    assert result.stopped_early is False
    events = await _trace_events(db, audit_event_id)
    assert _dedup_payloads(events) == []
    steps = await _steps(db, audit_event_id)
    assert {s.status for s in steps} == {AuditStepStatus.SUCCESS.value}


# ---------------------------------------------------------------------------
# A write tool: refused, never replayed, never dispatched twice
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_write_is_refused_and_never_dispatched(db):
    """An explicitly mutating tool's identical call is refused — the model
    is told it was not repeated, and gets no result back."""
    w, persona = await _world(db, {"create_order": _WRITE})
    args = {"customer": "ACME", "amount": 100}
    script = _Script([("create_order", args), ("create_order", dict(args))])
    result, mcp, audit_event_id = await _run_subagent(db, w, persona, script)

    assert mcp.dispatched == [("create_order", args)]
    assert result.final_text == "loop answer"
    refusal = script.tool_returns[1]
    assert "it was NOT repeated" in refusal
    assert "Alpha" not in refusal  # refused, never replayed
    events = await _trace_events(db, audit_event_id)
    types = [e.event_type for e in events]
    assert types.count(TraceEventType.TOOL_CALLED.value) == 1
    assert _dedup_payloads(events) == [
        {
            "persona_name": persona.name,
            "mcp_server": w.server.display_name,
            "mcp_tool": "create_order",
            "repeat": 2,
            "mutating": True,
            "action": "refused",
        }
    ]
    steps = await _steps(db, audit_event_id)
    assert [s.status for s in steps] == [
        AuditStepStatus.SUCCESS.value,
        AuditStepStatus.ERROR.value,
    ]
    assert "refused" in steps[1].response_summary


@pytest.mark.asyncio
async def test_unclassified_tool_repeat_is_replayed_not_refused(db):
    """An unclassified tool (no readOnlyHint/destructiveHint — the
    classification is ``None``) is replayed like a read tool, never refused
    (decision): the guard dispatches nothing in either branch, so
    the dispatch fail-safe "unclassified is a write" does not apply. Still
    one dispatch only."""
    w, persona = await _world(db, {"list_items": None})
    script = _Script([("list_items", {}), ("list_items", {})])
    result, mcp, audit_event_id = await _run_subagent(db, w, persona, script)

    assert mcp.dispatched == [("list_items", {})]
    assert result.final_text == "loop answer"
    replay = script.tool_returns[1]
    assert replay.startswith("You already called `list_items` with these arguments this turn")
    assert "Alpha" in replay  # the earlier result came back
    assert "NOT repeated" not in replay
    events = await _trace_events(db, audit_event_id)
    types = [e.event_type for e in events]
    assert types.count(TraceEventType.TOOL_CALLED.value) == 1
    assert _dedup_payloads(events) == [
        {
            "persona_name": persona.name,
            "mcp_server": w.server.display_name,
            "mcp_tool": "list_items",
            "repeat": 2,
            "mutating": False,
            "action": "replayed",
        }
    ]
    steps = await _steps(db, audit_event_id)
    assert "replayed" in steps[1].response_summary


@pytest.mark.asyncio
async def test_duplicate_write_of_an_invoked_skill_is_refused(db):
    """The same chokepoint for a skill-declared tool: the declared row's
    ``mutating`` override classifies it."""
    w, persona = await _world(db, {"list_items": _READ})
    write_server = await _server(db, {"post_entry": None}, display_name="Ledger")
    skill = Skill(name=f"post-{uuid.uuid4().hex[:8]}", display_name="Post", enabled=True)
    db.add(skill)
    await db.flush()
    db.add(
        SkillTool(
            skill_id=skill.id, mcp_server_id=write_server.id, mcp_tool="post_entry", mutating=True
        )
    )
    await db.flush()
    await offer_skill(db, persona.id, skill.id)

    script = _Script([(skill.name, {"x": 1}), (skill.name, {"x": 1})])
    result, mcp, audit_event_id = await _run_subagent(db, w, persona, script, skill_id=skill.id)

    assert mcp.dispatched == [("post_entry", {"x": 1})]
    assert f"You already called `{skill.name}`" in script.tool_returns[1]
    events = await _trace_events(db, audit_event_id)
    [payload] = _dedup_payloads(events)
    assert (payload["action"], payload["mutating"]) == ("refused", True)


# ---------------------------------------------------------------------------
# Cap counting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_replayed_call_counts_toward_the_cap(db):
    """t1, t1 (replayed), t2, t3, t4 is five calls: a sixth is past the
    persona's hard limit (5 here) and stops the run early — the
    replay counted though nothing was dispatched for it."""
    w, persona = await _world(db, {f"t{i}": _READ for i in range(1, 6)})
    persona.automation_tool_call_hard_limit = 5
    await db.flush()
    script = _Script(
        [("t1", {}), ("t1", {}), ("t2", {}), ("t3", {}), ("t4", {}), ("t5", {})],
    )
    result, mcp, audit_event_id = await _run_subagent(db, w, persona, script)

    assert [name for name, _ in mcp.dispatched] == ["t1", "t2", "t3", "t4"]
    assert result.stopped_early is True
    assert len(result.calls) == 4
    steps = await _steps(db, audit_event_id)
    assert [s.position for s in steps] == list(range(5))


# ---------------------------------------------------------------------------
# Transient retries, error results and parallel identical calls
# ---------------------------------------------------------------------------


def _subagent_patches(resolve, mcp: _Mcp):
    return (
        patch("backend.agents.groups.base.resolve_model", side_effect=resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
        patch("backend.agents.llm.asyncio.sleep"),
    )


@pytest.mark.asyncio
async def test_transient_error_then_a_looping_model_ends_with_the_gathered_answer(db):
    """Request 2 of the loop fails transiently, so
    ``run_agent_with_retry`` re-runs the loop. The guard's record survives
    the retry: the retried attempt's identical calls are repeat 2
    (replayed) and 3 (``RepeatCallLoopEnded``). That exception must leave
    the retry unwrapped — not become ``LLMTransientError`` — so the run
    ends with the tools-free answer."""
    w, persona = await _world(db, {"list_items": _READ})
    state = {"req": 0, "raised": False}

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if not info.function_tools:
            return ModelResponse(parts=[TextPart(content="final from gathered")])
        state["req"] += 1
        if state["req"] == 2 and not state["raised"]:
            state["raised"] = True
            raise ModelHTTPError(status_code=503, model_name="m", body="busy")
        return ModelResponse(parts=[ToolCallPart(tool_name="list_items", args={})])

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    mcp = _Mcp()
    audit_event_id = uuid.uuid4()
    p1, p2, p3 = _subagent_patches(_resolve, mcp)
    with p1, p2, p3:
        result = await PersonaSubagent(persona.id, None).run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="what items?",
            db=db,
        )

    assert state["raised"] is True
    assert result.final_text == "final from gathered"
    assert result.stopped_early is False
    assert mcp.dispatched == [("list_items", {})]
    events = await _trace_events(db, audit_event_id)
    assert TraceEventType.LLM_RETRYING.value in [e.event_type for e in events]
    assert [(p["repeat"], p["action"]) for p in _dedup_payloads(events)] == [
        (2, "replayed"),
        (3, "ended_loop"),
    ]


@pytest.mark.asyncio
async def test_a_write_dispatched_before_a_transient_retry_is_not_dispatched_again(db):
    """The record surviving the retry is the stronger guarantee: a write
    that already ran in the failed attempt is refused in the retried one,
    never dispatched twice."""
    w, persona = await _world(db, {"create_order": _WRITE})
    args = {"customer": "ACME", "amount": 100}
    state = {"req": 0, "raised": False}

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        state["req"] += 1
        if state["req"] == 2 and not state["raised"]:
            state["raised"] = True
            raise ModelHTTPError(status_code=503, model_name="m", body="busy")
        last = messages[-1]
        returned = isinstance(last, ModelRequest) and any(
            isinstance(p, ToolReturnPart) for p in last.parts
        )
        if returned:
            return ModelResponse(parts=[TextPart(content="invoice handled")])
        return ModelResponse(parts=[ToolCallPart(tool_name="create_order", args=dict(args))])

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    mcp = _Mcp()
    audit_event_id = uuid.uuid4()
    p1, p2, p3 = _subagent_patches(_resolve, mcp)
    with p1, p2, p3:
        result = await PersonaSubagent(persona.id, None).run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="bill ACME",
            db=db,
        )

    assert state["raised"] is True
    assert result.final_text == "invoice handled"
    assert mcp.dispatched == [("create_order", args)]
    events = await _trace_events(db, audit_event_id)
    assert [p["action"] for p in _dedup_payloads(events)] == ["refused"]


@pytest.mark.asyncio
async def test_an_is_error_result_is_not_recorded_so_its_repeat_is_dispatched(db):
    """A result flagged ``isError`` that came back without raising
    (the local relay path) is not a successful call — the model's identical
    retry is dispatched, never replayed."""
    w, persona = await _world(db, {"list_items": _READ})
    script = _Script([("list_items", {}), ("list_items", {})])
    dispatched: list[dict] = []

    async def _call(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append(dict(arguments))
        if len(dispatched) == 1:
            return {"isError": True, "content": [{"type": "text", "text": "upstream busy"}]}
        return {"items": ["Alpha"]}

    async def _resolve(model_id, _db):
        return script.model()

    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_call),
    ):
        result = await PersonaSubagent(persona.id, None).run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="what items?",
            db=db,
        )

    assert dispatched == [{}, {}]
    assert result.final_text == "loop answer"
    events = await _trace_events(db, audit_event_id)
    assert _dedup_payloads(events) == []


@pytest.mark.asyncio
async def test_parallel_identical_calls_in_one_response_dispatch_once(db):
    """Two identical calls in ONE model response: the first is dispatched,
    the second replayed (tools run sequentially)."""
    w, persona = await _world(db, {"list_items": _READ})
    n = [0]

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n[0] += 1
        if n[0] == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(tool_name="list_items", args={}, tool_call_id="a"),
                    ToolCallPart(tool_name="list_items", args={}, tool_call_id="b"),
                ]
            )
        return ModelResponse(parts=[TextPart(content="loop answer")])

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    mcp = _Mcp()
    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
    ):
        result = await PersonaSubagent(persona.id, None).run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="what items?",
            db=db,
        )

    assert mcp.dispatched == [("list_items", {})]
    assert result.final_text == "loop answer"
    events = await _trace_events(db, audit_event_id)
    assert [(p["repeat"], p["action"]) for p in _dedup_payloads(events)] == [(2, "replayed")]


@pytest.mark.asyncio
async def test_the_streaming_path_ends_the_loop_and_streams_the_answer(db):
    """With a chunk callback the loop runs with ``FinalTextStreamer`` as its
    ``event_stream_handler``: the guard still ends it, and the tools-free
    answer streams."""
    w, persona = await _world(db, {"list_items": _READ})
    answer = "Final from gathered results: you have an Alpha and a Beta item."

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if not info.function_tools:
            return ModelResponse(parts=[TextPart(content=answer)])
        return ModelResponse(parts=[ToolCallPart(tool_name="list_items", args={})])

    async def sfn(messages: list[ModelMessage], info: AgentInfo):
        if not info.function_tools:
            for i in range(0, len(answer), 20):
                yield answer[i : i + 20]
            return
        yield {0: DeltaToolCall(name="list_items", json_args="{}")}

    async def _resolve(model_id, _db):
        return FunctionModel(fn, stream_function=sfn)

    chunks: list[str] = []

    async def _chunk(text_: str) -> None:
        chunks.append(text_)

    mcp = _Mcp()
    audit_event_id = uuid.uuid4()
    token = _text_chunk_cb.set(_chunk)
    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
        ):
            result = await PersonaSubagent(persona.id, None).run(
                user_id=w.user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="what items?",
                db=db,
            )
    finally:
        _text_chunk_cb.reset(token)

    assert mcp.dispatched == [("list_items", {})]
    assert result.final_text == answer
    assert result.answer_streamed is True
    assert "".join(chunks) == answer
    events = await _trace_events(db, audit_event_id)
    assert [p["action"] for p in _dedup_payloads(events)] == ["replayed", "ended_loop"]


@pytest.mark.asyncio
async def test_a_nested_consult_keeps_its_own_record_and_the_relay_rule_is_applied(db):
    """The outer run calls ``list_items {}``, then consults persona B,
    whose own run makes the SAME call — dispatched, since B keeps its own
    record. The outer run then repeats it twice: replayed, then the loop
    ends; the final call's prompt carries ``CONSULT_RELAY_RULE``
    because a gathered call was a consult."""
    w, persona = await _world(db, {"list_items": _READ})
    b_model = await _make_model(db, w.provider.id)
    persona_b = await make_persona(db, model_id=b_model.id, name=f"b-{uuid.uuid4().hex[:8]}")
    await attach_server(db, persona_b.id, w.server.id, None)
    await connect(db, w.user.id, persona_b.id)

    outer = _Script(
        [
            ("list_items", {}),
            (CONSULT_PERSONA_TOOL_NAME, {"persona": str(persona_b.id), "question": "check"}),
        ],
        forever=("list_items", {}),
    )
    b_n = [0]

    def b_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        b_n[0] += 1
        if b_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="list_items", args={})])
        return ModelResponse(parts=[TextPart(content="B checked")])

    async def b_stream(messages: list[ModelMessage], info: AgentInfo):
        yield "B checked"

    async def _resolve(model_id, _db):
        if model_id == b_model.id:
            return FunctionModel(b_fn, stream_function=b_stream)
        return outer.model()

    mcp = _Mcp()
    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
    ):
        result = await PersonaSubagent(persona.id, None).run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="what items?",
            db=db,
            consultable=(
                ConsultTarget(
                    persona_id=persona_b.id,
                    persona_name=persona_b.name,
                    description="B",
                ),
            ),
        )

    assert mcp.dispatched == [("list_items", {}), ("list_items", {})]
    assert result.final_text == "final answer"
    events = await _trace_events(db, audit_event_id)
    assert [(p["persona_name"], p["action"]) for p in _dedup_payloads(events)] == [
        (persona.name, "replayed"),
        (persona.name, "ended_loop"),
    ]
    assert CONSULT_RELAY_RULE in outer.final_system_prompts[0]


@pytest.mark.asyncio
async def test_the_relay_rule_is_absent_without_a_consult(db):
    w, persona = await _world(db, {"list_items": _READ})
    script = _Script(forever=("list_items", {}))
    await _run_subagent(db, w, persona, script)
    assert script.final_system_prompts and CONSULT_RELAY_RULE not in script.final_system_prompts[0]
