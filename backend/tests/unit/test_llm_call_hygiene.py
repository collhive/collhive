"""Unit tests for LLM call hygiene: usage accumulation, aggregate_usage, title retry.

All tests are hermetic — no database, no network.  Uses FunctionModel / fake
agents following the patterns in test_llm_fallback.py and
test_strict_routing_and_selection.py.
"""

import dataclasses
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from backend.agents.backups import ResolvedModels
from backend.agents.llm import (
    BackupList,
    _aggregate_usage,
    _usage_to_jsonable,
    debug_mode_ctx,
    introspect_agent_for_trace,
    run_agent_streaming,
    run_agent_with_retry,
)
from backend.constants import LLM_REQUEST_LIMIT, TITLE_MAX_TOKENS, TITLE_TEMPERATURE
from backend.db.constants import TraceEventType

# ---------------------------------------------------------------------------
# Fake result / agent helpers (mirrors test_llm_fallback.py)
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class _FakeUsage:
    """Minimal usage object that dataclasses.asdict() can serialise."""

    input_tokens: int = 10
    output_tokens: int = 5
    requests: int = 1


class _FakeResult:
    """Minimal run-result stand-in."""

    def __init__(self, output: str = "ok", usage: _FakeUsage | None = None) -> None:
        self.output = output
        self.usage = usage or _FakeUsage()

    def all_messages(self) -> list:
        return []


class _FakeAgent:
    """Controllable fake agent that records every run() call."""

    def __init__(
        self,
        result: _FakeResult | None = None,
        raise_exc: Exception | None = None,
    ) -> None:
        self._result = result or _FakeResult()
        self._raise_exc = raise_exc
        self.run_calls: list[dict] = []
        self.model = MagicMock()
        self.model.model_name = "fake-model"

    async def run(self, input: object, **kwargs: object) -> _FakeResult:  # noqa: A002
        self.run_calls.append({"input": input, "kwargs": kwargs})
        if self._raise_exc is not None:
            raise self._raise_exc
        return self._result


# ===========================================================================
# Part 2a: _aggregate_usage
# ===========================================================================


def test_aggregate_usage_sums_correctly():
    """_aggregate_usage sums input_tokens, output_tokens, requests across calls."""
    calls = [
        {"agent_purpose": "route", "input_tokens": 100, "output_tokens": 20, "requests": 1},
        {"agent_purpose": "select_skill", "input_tokens": 50, "output_tokens": 10, "requests": 1},
        {
            "agent_purpose": "synthesise",
            "input_tokens": 200,
            "output_tokens": 80,
            "requests": 1,
        },
    ]
    result = _aggregate_usage(calls)
    assert result is not None
    assert result["input_tokens"] == 350
    assert result["output_tokens"] == 110
    assert result["requests"] == 3
    assert result["calls"] is calls


def test_aggregate_usage_tolerates_missing_keys():
    """_aggregate_usage treats missing numeric fields as zero (doesn't crash)."""
    calls = [
        {"agent_purpose": "route"},  # no token fields at all
        {"agent_purpose": "answer_directly", "input_tokens": None, "output_tokens": 8},
    ]
    result = _aggregate_usage(calls)
    assert result is not None
    assert result["input_tokens"] == 0
    assert result["output_tokens"] == 8
    assert result["requests"] == 0


def test_aggregate_usage_empty_returns_none():
    """_aggregate_usage returns None for an empty call list."""
    assert _aggregate_usage([]) is None


def test_aggregate_usage_single_call():
    """_aggregate_usage works correctly with a single call."""
    calls = [
        {
            "agent_purpose": "title_generation",
            "input_tokens": 30,
            "output_tokens": 5,
            "requests": 1,
        }
    ]
    result = _aggregate_usage(calls)
    assert result is not None
    assert result["input_tokens"] == 30
    assert result["output_tokens"] == 5
    assert result["requests"] == 1
    assert len(result["calls"]) == 1


# ===========================================================================
# Part 2b: run_agent_with_retry appends to usage_out
# ===========================================================================


@pytest.mark.asyncio
async def test_run_agent_with_retry_appends_usage_on_success():
    """When usage_out is provided, run_agent_with_retry appends a dict after success."""
    fake_usage = _FakeUsage(input_tokens=42, output_tokens=7, requests=1)
    agent = _FakeAgent(result=_FakeResult("answer", usage=fake_usage))
    usage_out: list[dict] = []

    result = await run_agent_with_retry(
        agent,
        "hello",
        agent_purpose="test_purpose",
        usage_out=usage_out,
    )

    assert result.output == "answer"
    assert len(usage_out) == 1
    entry = usage_out[0]
    assert entry["agent_purpose"] == "test_purpose"
    assert entry["input_tokens"] == 42
    assert entry["output_tokens"] == 7
    assert entry["requests"] == 1


@pytest.mark.asyncio
async def test_run_agent_with_retry_no_usage_out_does_not_append():
    """When usage_out is None (default), no usage is recorded — no error raised."""
    agent = _FakeAgent()
    # No usage_out kwarg — should run fine
    result = await run_agent_with_retry(agent, "hello", agent_purpose="test_purpose")
    assert result.output == "ok"


@pytest.mark.asyncio
async def test_run_agent_with_retry_passes_usage_limits():
    """run_agent_with_retry passes usage_limits with request_limit == LLM_REQUEST_LIMIT."""
    agent = _FakeAgent()

    await run_agent_with_retry(agent, "hello", agent_purpose="test_purpose")

    assert len(agent.run_calls) == 1
    call_kwargs = agent.run_calls[0]["kwargs"]
    usage_limits = call_kwargs.get("usage_limits")
    assert usage_limits is not None, "usage_limits must be passed to agent.run"
    assert usage_limits.request_limit == LLM_REQUEST_LIMIT


@pytest.mark.asyncio
async def test_run_agent_with_retry_forwards_message_history():
    """Extra kwargs like message_history are forwarded unchanged to agent.run."""
    agent = _FakeAgent()
    fake_history = [MagicMock(), MagicMock()]

    await run_agent_with_retry(
        agent,
        "prompt",
        agent_purpose="test",
        message_history=fake_history,
    )

    call_kwargs = agent.run_calls[0]["kwargs"]
    assert call_kwargs.get("message_history") is fake_history


@pytest.mark.asyncio
async def test_run_agent_with_retry_usage_capture_defensive_never_raises():
    """Even if result.usage breaks dataclasses.asdict, usage capture never raises."""

    class _BadUsage:
        """Breaks dataclasses.asdict because it's not a dataclass."""

        input_tokens = 5

    class _BadResult:
        output = "ok"
        usage = _BadUsage()

        def all_messages(self) -> list:
            return []

    class _BadAgent:
        model = MagicMock()
        model.model_name = "bad"

        async def run(self, input: object, **kwargs: object) -> _BadResult:  # noqa: A002
            return _BadResult()

    usage_out: list[dict] = []
    # Should NOT raise even though _BadUsage is not a real dataclass
    result = await run_agent_with_retry(_BadAgent(), "hi", agent_purpose="x", usage_out=usage_out)
    # usage_out may be empty (asdict failed silently) — the important thing is no exception
    assert result.output == "ok"


# ===========================================================================
# Part 3b: title_generator uses correct model_settings constants
# ===========================================================================


def test_title_temperature_and_max_tokens_constants():
    """TITLE_TEMPERATURE and TITLE_MAX_TOKENS have the expected values."""
    assert TITLE_TEMPERATURE == 0.3
    assert TITLE_MAX_TOKENS == 64


@pytest.mark.asyncio
async def test_title_generator_calls_run_agent_with_retry_fallback(monkeypatch):
    """generate_title() calls run_agent_with_retry with agent_purpose='title_generation'."""
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

    # Build a minimal fake DB session that satisfies the title generator's DB queries
    mock_conv = MagicMock()
    mock_conv.title = None  # no existing title
    mock_conv.title_user_set = False  # a real row's default

    from backend.db.models.conversations import Message

    user_msg = MagicMock(spec=Message)
    user_msg.role = "user"
    user_msg.content = b"encrypted"

    assistant_msg = MagicMock(spec=Message)
    assistant_msg.role = "assistant"
    assistant_msg.content = b"encrypted"

    msgs_scalars = MagicMock()
    msgs_scalars.all.return_value = [user_msg, assistant_msg]
    msgs_execute_result = MagicMock()
    msgs_execute_result.scalars.return_value = msgs_scalars

    db = AsyncMock(spec=AsyncSession)
    # Third execute is the conditional title UPDATE: one row written.
    update_execute_result = MagicMock()
    update_execute_result.rowcount = 1

    db.execute = AsyncMock(side_effect=[msgs_execute_result, update_execute_result])
    db.get = AsyncMock(return_value=mock_conv)
    db.commit = AsyncMock()

    captured_calls: list[dict] = []

    async def _fake_run_agent_with_retry(agent: Any, prompt: Any, **kwargs: Any) -> Any:
        captured_calls.append({"agent": agent, "prompt": prompt, "kwargs": kwargs})
        result = MagicMock()
        result.output = "Some Title"
        return result

    with (
        patch(
            "backend.services._conversations_title_generator.resolve_model",
            new=AsyncMock(return_value=MagicMock()),
        ),
        patch("backend.services._conversations_title_generator.Agent", return_value=MagicMock()),
        patch(
            "backend.services._conversations_title_generator.decrypt_message_content",
            new=AsyncMock(return_value="some text"),
        ),
        patch(
            "backend.services._conversations_title_generator.encrypt_message_content",
            new=AsyncMock(return_value=b"encrypted-title"),
        ),
        # The title generator's model list — this mocked db
        # serves only the message reads: it is "set" (one entry), resolves to
        # the mocked model with no backups.
        patch(
            "backend.services._conversations_title_generator.model_settings.load_list",
            new=AsyncMock(return_value=[object()]),
        ),
        patch(
            "backend.services._conversations_title_generator.resolve_system_models",
            new=AsyncMock(return_value=ResolvedModels(MagicMock(), BackupList(), uuid.uuid4())),
        ),
        patch(
            "backend.services._conversations_title_generator.run_agent_with_retry_fallback",
            side_effect=_fake_run_agent_with_retry,
        ),
    ):
        from backend.services import _conversations_title_generator as title_generator

        await title_generator.generate_title(db, uuid.uuid4(), uuid.uuid4())

    assert len(captured_calls) == 1, "run_agent_with_retry_fallback must be called exactly once"
    assert captured_calls[0]["kwargs"].get("agent_purpose") == "title_generation"


@pytest.mark.asyncio
async def test_title_generator_agent_uses_model_settings(monkeypatch):
    """The Agent constructed by generate_title has the correct model_settings."""
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

    mock_conv = MagicMock()
    mock_conv.title = None
    mock_conv.title_user_set = False

    from backend.db.models.conversations import Message

    user_msg = MagicMock(spec=Message)
    user_msg.role = "user"
    user_msg.content = b"encrypted"

    assistant_msg = MagicMock(spec=Message)
    assistant_msg.role = "assistant"
    assistant_msg.content = b"encrypted"

    msgs_scalars = MagicMock()
    msgs_scalars.all.return_value = [user_msg, assistant_msg]
    msgs_execute_result = MagicMock()
    msgs_execute_result.scalars.return_value = msgs_scalars

    db = AsyncMock(spec=AsyncSession)
    # Third execute is the conditional title UPDATE: one row written.
    update_execute_result = MagicMock()
    update_execute_result.rowcount = 1

    db.execute = AsyncMock(side_effect=[msgs_execute_result, update_execute_result])
    db.get = AsyncMock(return_value=mock_conv)
    db.commit = AsyncMock()

    constructed_agents: list[Any] = []

    class _CapturingAgent:
        """Intercepts Agent construction to capture kwargs."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            constructed_agents.append(kwargs)
            self._model_settings = kwargs.get("model_settings")

    async def _fake_run_agent_with_retry(agent: Any, prompt: Any, **kwargs: Any) -> Any:
        result = MagicMock()
        result.output = "My Title"
        return result

    with (
        patch("backend.services._conversations_title_generator.Agent", _CapturingAgent),
        patch(
            "backend.services._conversations_title_generator.resolve_model",
            new=AsyncMock(return_value=MagicMock()),
        ),
        patch(
            "backend.services._conversations_title_generator.decrypt_message_content",
            new=AsyncMock(return_value="some text"),
        ),
        patch(
            "backend.services._conversations_title_generator.encrypt_message_content",
            new=AsyncMock(return_value=b"encrypted-title"),
        ),
        # The title generator's model list — this mocked db
        # serves only the message reads: it is "set" (one entry), resolves to
        # the mocked model with no backups.
        patch(
            "backend.services._conversations_title_generator.model_settings.load_list",
            new=AsyncMock(return_value=[object()]),
        ),
        patch(
            "backend.services._conversations_title_generator.resolve_system_models",
            new=AsyncMock(return_value=ResolvedModels(MagicMock(), BackupList(), uuid.uuid4())),
        ),
        patch(
            "backend.services._conversations_title_generator.run_agent_with_retry_fallback",
            side_effect=_fake_run_agent_with_retry,
        ),
    ):
        from backend.services import _conversations_title_generator as title_generator

        await title_generator.generate_title(db, uuid.uuid4(), uuid.uuid4())

    assert len(constructed_agents) == 1, "Agent should be constructed exactly once"
    model_settings = constructed_agents[0].get("model_settings")
    assert model_settings is not None, "Agent must be constructed with model_settings"
    assert model_settings.get("temperature") == TITLE_TEMPERATURE
    assert model_settings.get("max_tokens") == TITLE_MAX_TOKENS


# ===========================================================================
# Part 3c: LLM_REQUEST_LIMIT constant
# ===========================================================================


def test_llm_request_limit_constant():
    """LLM_REQUEST_LIMIT has the expected value."""
    assert LLM_REQUEST_LIMIT == 5


# ===========================================================================
# Part 4: LLM_REQUEST_PAYLOAD debug trace — `tools` field regression guard
#
# Regression test for the bug where `llm.py` read function-tool names via
# `getattr(agent, "_function_tools", {})`, an attribute pydantic-ai 1.106
# moved to `agent._function_toolset.tools`. The stale attribute name silently
# produced `tools: null` in the LLM_REQUEST_PAYLOAD debug trace for EVERY
# tool-having agent for months, with no test catching it. This test drives a
# REAL pydantic-ai `Agent` (not a hand-rolled fake) with a real function tool
# registered, through the real `run_agent_streaming` debug-trace path, so it
# also serves as a canary for a future pydantic-ai rename of that attribute
#: if it moves again, this test must fail loudly instead of the
# trace silently reverting to null.
# ===========================================================================


def _get_weather(city: str) -> str:
    """A trivial function tool used to populate agent._function_toolset."""
    return f"sunny in {city}"


@pytest.mark.asyncio
async def test_llm_request_payload_trace_includes_function_tool_names():
    """LLM_REQUEST_PAYLOAD's `tools` field lists registered function-tool names.

    Drives a real pydantic-ai Agent (FunctionModel + a real registered
    function tool) through run_agent_streaming with debug_mode_ctx on, and
    asserts the captured LLM_REQUEST_PAYLOAD trace event's
    payload["tools"] contains the tool's name — not null/empty.
    """
    from pydantic_ai import Agent
    from pydantic_ai.models.function import FunctionModel

    async def stream_fn(messages, info):
        yield "sunny, no need to call the tool"

    agent = Agent(FunctionModel(stream_function=stream_fn), tools=[_get_weather])

    emitted: list[dict] = []

    def capture_write(audit_id, seq, event_type, actor, payload):
        emitted.append({"event_type": event_type, "seq": seq, "payload": payload})

    audit_id = uuid4()
    seq = [0]

    token = debug_mode_ctx.set(True)
    try:
        with patch("backend.agents.llm.write_trace_event", side_effect=capture_write):
            await run_agent_streaming(
                agent,
                "What's the weather?",
                audit_event_id=audit_id,
                seq=seq,
                actor="subagent",
                agent_purpose="test_tools_trace",
            )
    finally:
        debug_mode_ctx.reset(token)

    request_events = [e for e in emitted if e["event_type"] == TraceEventType.LLM_REQUEST_PAYLOAD]
    assert len(request_events) == 1, f"Expected 1 LLM_REQUEST_PAYLOAD event, got: {emitted}"

    tools = request_events[0]["payload"]["tools"]
    assert tools is not None, (
        "payload['tools'] is null — the function-tool-name attribute read in "
        "llm.py (agent._function_toolset.tools) is broken again; "
    )
    assert "_get_weather" in tools


@pytest.mark.asyncio
async def test_llm_request_payload_trace_tools_null_when_toolset_absent():
    """Graceful degradation: no `_function_toolset` attr → tools is None, no crash.

    Mirrors the defensive `getattr(..., None)` fallback in llm.py — an agent
    stand-in without the attribute must not crash the debug trace.
    """

    class _ToollessAgent:
        model = MagicMock()
        model.model_name = "fake-model"
        _system_prompts = ()

        def run_stream(self, _input, **_kwargs):
            raise AssertionError("model should not be called before the trace is captured")

    emitted: list[dict] = []

    def capture_write(audit_id, seq, event_type, actor, payload):
        emitted.append({"event_type": event_type, "seq": seq, "payload": payload})

    audit_id = uuid4()
    seq = [0]

    token = debug_mode_ctx.set(True)
    try:
        with (
            patch("backend.agents.llm.write_trace_event", side_effect=capture_write),
            pytest.raises(AssertionError),
        ):
            await run_agent_streaming(
                _ToollessAgent(),
                "hi",
                audit_event_id=audit_id,
                seq=seq,
                actor="subagent",
                agent_purpose="test_tools_trace_absent",
            )
    finally:
        debug_mode_ctx.reset(token)

    request_events = [e for e in emitted if e["event_type"] == TraceEventType.LLM_REQUEST_PAYLOAD]
    assert len(request_events) == 1
    assert request_events[0]["payload"]["tools"] is None


# ===========================================================================
# Part 5: introspect_agent_for_trace — consolidated trace-introspection helper
#
# Pydantic-ai 1.x -> 2.40.0: the three attribute reads used by
# the LLM_REQUEST_PAYLOAD debug trace (system prompt, function-tool names,
# output-tool schemas) were duplicated across run_agent_with_retry /
# run_agent_streaming and consolidated into one helper so a future
# pydantic-ai rename only needs a single fix site. As of 2.40.0, tool_names
# has a public accessor (Agent.toolsets); system_prompt and output_tools
# still don't and stay on the private-attribute path. This helper must NEVER
# raise, on any input — it feeds a debug trace, never the actual LLM call.
# ===========================================================================


def test_introspect_agent_for_trace_real_agent_full_shape():
    """A real Agent with a system prompt, a function tool, and a strict
    ToolOutput yields non-null system_prompt/tool_names/output_tools."""
    from pydantic import BaseModel
    from pydantic_ai import Agent, Tool, ToolOutput
    from pydantic_ai.models.test import TestModel

    class _RouteOut(BaseModel):
        group_name: str

    def _call(**kwargs: object) -> str:
        return "ok"

    tool = Tool.from_schema(
        function=_call,
        name="mytool",
        description="a test tool",
        json_schema={"type": "object", "properties": {}},
    )

    agent = Agent(
        TestModel(),
        tools=[tool],
        output_type=[ToolOutput(_RouteOut, name="route", strict=True)],
        system_prompt="You are a helpful assistant.",
    )

    result = introspect_agent_for_trace(agent)

    assert result["system_prompt"] == "You are a helpful assistant."
    assert result["tool_names"] == ["mytool"]
    assert result["output_tools"] is not None
    names = [t["name"] for t in result["output_tools"]]
    assert "route" in names
    route_def = next(t for t in result["output_tools"] if t["name"] == "route")
    assert route_def["strict"] is True
    assert route_def["parameters_json_schema"]["properties"]["group_name"]["type"] == "string"


def test_introspect_agent_reports_instructions_as_the_system_prompt():
    """The per-run prompt is passed as ``instructions=``; the debug
    payload must still show it."""
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel

    agent = Agent(TestModel(), instructions="You are the finance persona.")

    assert introspect_agent_for_trace(agent)["system_prompt"] == "You are the finance persona."


@pytest.mark.parametrize(
    "arbitrary",
    [
        None,
        object(),
        {},
        {"_system_prompts": "not-a-tuple"},
        "a plain string",
        42,
        [],
        MagicMock(),
    ],
)
def test_introspect_agent_for_trace_never_raises_on_arbitrary_object(arbitrary):
    """Never raises regardless of what's passed — degrades every field to None/empty."""
    result = introspect_agent_for_trace(arbitrary)

    assert isinstance(result, dict)
    assert set(result.keys()) == {"system_prompt", "tool_names", "output_tools"}
    assert isinstance(result["system_prompt"], str)
    assert result["tool_names"] is None or isinstance(result["tool_names"], list)
    assert result["output_tools"] is None or isinstance(result["output_tools"], list)


def test_introspect_agent_for_trace_missing_attrs_degrade_gracefully():
    """An agent-shaped object missing every introspected attribute yields safe defaults."""

    class _BareAgent:
        pass

    result = introspect_agent_for_trace(_BareAgent())

    assert result["system_prompt"] == ""
    assert result["tool_names"] is None
    assert result["output_tools"] is None


# ===========================================================================
# Part 6: _usage_to_jsonable — Decimal cost regression.
# pydantic-ai 2.x added ``RunUsage.cost: Decimal | None`` populated on every
# priced real-provider response; plain ``dataclasses.asdict(usage)`` therefore
# leaks a Decimal into a dict that ends up written to a Postgres JSONB column
# via plain ``json.dumps`` — TestModel/FunctionModel (used everywhere else in
# this file) never set ``cost``, so this hole is invisible to every other
# test here and needs its own dedicated coverage.
# ===========================================================================


def test_usage_to_jsonable_coerces_real_run_usage_cost():
    """A real pydantic-ai RunUsage carrying Decimal cost survives json.dumps as a float."""
    import decimal
    import json as _json

    from pydantic_ai.usage import RunUsage

    usage = RunUsage(requests=1, input_tokens=10, output_tokens=5, cost=decimal.Decimal("0.00024"))

    result = _usage_to_jsonable(usage)

    # Round-trips through json.dumps cleanly — this is exactly what
    # SQLAlchemy's default JSON encoder does for a JSONB column write.
    dumped = _json.dumps(result)
    reloaded = _json.loads(dumped)
    assert reloaded["cost"] == 0.00024
    assert isinstance(result["cost"], float)
    assert result["input_tokens"] == 10
    assert result["output_tokens"] == 5
    assert result["requests"] == 1


def test_usage_to_jsonable_coerces_nested_decimal():
    """A Decimal nested inside a dict/list field (not just top-level cost) is also coerced.

    Defensive against a future pydantic-ai field re-introducing a Decimal
    somewhere other than the known ``cost`` field.
    """
    import dataclasses
    import decimal
    import json as _json

    @dataclasses.dataclass
    class _UsageWithNestedDecimal:
        input_tokens: int = 10
        output_tokens: int = 5
        requests: int = 1
        cost: decimal.Decimal | None = decimal.Decimal("1.5")
        details: dict = dataclasses.field(
            default_factory=lambda: {
                "per_model": [{"name": "gemini", "cost": decimal.Decimal("0.75")}]
            }
        )

    result = _usage_to_jsonable(_UsageWithNestedDecimal())

    # Must not raise — nested Decimal inside details.per_model[0].cost too.
    _json.dumps(result)
    assert result["cost"] == 1.5
    assert isinstance(result["cost"], float)
    nested_cost = result["details"]["per_model"][0]["cost"]
    assert nested_cost == 0.75
    assert isinstance(nested_cost, float)


@pytest.mark.asyncio
async def test_aggregate_usage_stays_jsonable_with_decimal_cost_end_to_end():
    """Regression test: run_agent_with_retry -> usage_out ->
    _aggregate_usage must produce a dict that survives json.dumps even when the
    underlying RunUsage carried a Decimal cost.

    This is the exact path that broke in production: chat.py / the automations
    runner / admin-AI endpoints all pass an accumulator list as ``usage_out``
    across one or more run_agent_with_retry calls, then hand the aggregate to
    a SQLAlchemy JSONB column (``audit_tool_calls.token_usage`` /
    ``audit_admin_actions.draft_payload``).
    """
    import decimal
    import json as _json

    from pydantic_ai.usage import RunUsage

    real_usage = RunUsage(
        requests=1, input_tokens=100, output_tokens=20, cost=decimal.Decimal("0.00042")
    )
    agent = _FakeAgent(result=_FakeResult("answer", usage=real_usage))
    usage_out: list[dict] = []

    await run_agent_with_retry(
        agent,
        "hello",
        agent_purpose="synthesise",
        usage_out=usage_out,
    )

    aggregated = _aggregate_usage(usage_out)
    assert aggregated is not None

    # Must not raise TypeError: Object of type Decimal is not JSON serializable.
    dumped = _json.dumps(aggregated)
    reloaded = _json.loads(dumped)
    assert reloaded["input_tokens"] == 100
    assert reloaded["output_tokens"] == 20
    assert reloaded["calls"][0]["cost"] == 0.00042
    assert isinstance(aggregated["calls"][0]["cost"], float)


# ===========================================================================
# Part 7: source-scanning guards -- the "ONE chokepoint" claim, enforced.
# The tests above cover individual call
# sites through their OWN behaviour (a Decimal that survives json.dumps),
# but a per-site mutation proof found that 5 of the 6 real write sites are
# NOT independently exercised that way -- they either feed a trace payload
# captured through a patched writer (no json.dumps in the test path) or sit
# inside a `try/except Exception: pass` block where `dataclasses.asdict`
# itself never raises (the Decimal only detonates later, at the real JSONB
# insert). Nothing in the file guards a write site that doesn't exist YET
# either. These two tests close both gaps by reading the module's own
# source (AST, not a naive grep -- so a docstring mention of
# "dataclasses.asdict" or "_usage_to_jsonable" is never mistaken for a real
# call site).
# ===========================================================================


def _parse_llm_module_source():
    import ast
    import inspect

    import backend.agents.llm as llm_module

    return ast.parse(inspect.getsource(llm_module))


def test_dataclasses_asdict_is_the_sole_call_site_inside_usage_to_jsonable():
    """dataclasses.asdict(...) occurs EXACTLY ONCE in backend/agents/llm.py,
    inside `_usage_to_jsonable` -- the ONE chokepoint every usage-serialising
    write is supposed to funnel through.

    A second (or a relocated) call site reopens the exact silent-audit-loss
    bug that was fixed: a bare `dataclasses.asdict(usage)` leaks a Decimal
    (`RunUsage.cost`, pydantic-ai 2.x) into a dict that's later written to a
    Postgres JSONB column via plain `json.dumps`, which raises -- and
    `backend/telemetry/writer.py`'s fire-and-forget insert helper swallows
    that exception, so the row is silently never written. TestModel/
    FunctionModel never populate `cost`, so a bypassing write looks
    identical to a correct one in every other test in this file.
    """
    import ast

    tree = _parse_llm_module_source()

    def _is_dataclasses_asdict(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "asdict"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "dataclasses"
        )

    asdict_calls = [node for node in ast.walk(tree) if _is_dataclasses_asdict(node)]
    assert len(asdict_calls) == 1, (
        "Expected exactly one dataclasses.asdict(...) call site in "
        "backend/agents/llm.py (inside _usage_to_jsonable, the ONE "
        f"chokepoint) -- found {len(asdict_calls)} at line(s) "
        f"{[c.lineno for c in asdict_calls]}. A bare dataclasses.asdict "
        "write bypasses the Decimal-coercion fix and silently reopens "
        "the bug it fixed."
    )

    enclosing = [
        fn.name
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef) and asdict_calls[0] in list(ast.walk(fn))
    ]
    assert enclosing == ["_usage_to_jsonable"], (
        "The sole dataclasses.asdict(...) call site must live inside "
        f"_usage_to_jsonable; found it inside {enclosing!r} instead."
    )


def test_every_known_usage_write_site_calls_usage_to_jsonable():
    """Every `token_usage`-feeding write site in backend/agents/llm.py calls
    `_usage_to_jsonable(...)` -- checked against today's ACTUAL list of three
    sites (`run_agent_with_retry`'s success, feeding both the debug-trace
    payload and `usage_out`; `run_agent_streaming`'s success `usage_out`
    write), not just a floor count. Each wrapper is now ONE loop
    over its model's retry budget, so the separate retry-attempt copies of
    these writes (the old six) are gone.

    This is the gap the sibling test above cannot close on its own: a write
    site that builds its dict BY HAND (no `dataclasses.asdict` call
    anywhere, so nothing for that test to see) would still leak a raw
    `Decimal` -- only a positive assertion that the known sites call the
    chokepoint, at the count they call it today, catches that. Update this
    list deliberately (with matching new test coverage) if a genuinely new
    write site is ever added; do not raise this number to make a failure
    go away.
    """
    import ast

    tree = _parse_llm_module_source()

    call_lines = sorted(
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_usage_to_jsonable"
    )

    assert len(call_lines) == 3, (
        "Expected exactly 3 call sites for _usage_to_jsonable(...) in "
        f"backend/agents/llm.py, found {len(call_lines)} at line(s) "
        f"{call_lines}. If this is a deliberate new write site, add "
        "dedicated coverage for it (see Part 6 above) and only then "
        "update this count -- never raise it to silence a failure."
    )
