"""Each model call of a chat turn fits the conversation's history to the model
it is actually calling: the persona's run (tools-free), the
Continue, the regeneration after a ``stream_reset``, the routing call and the
stopped-early summary; the guard and a consulted persona's nested run are given
no history. A backup with a smaller context window gets a shorter history than
the first choice in the same prompt, and every attempt writes a ``history_fit``
row of counts only."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.agents._history import HistoryFit, LoadedHistory
from backend.agents.chat_policy import EffectivePolicy, run_policy_guard
from backend.agents.groups.base import PersonaSubagent
from backend.agents.llm import Backup, _text_chunk_cb
from backend.agents.supervisor import Supervisor, _Clarify, synthesise_tool_calls
from backend.db.constants import TraceEventType
from backend.providers.labels import ModelLabel, tag_model
from backend.tests.fixtures.persona_access import connect, make_persona, set_persona_backups
from backend.tests.integration.test_persona_model_resolution import (
    _make_model,
    _make_provider,
    _make_role_user,
    db,  # noqa: F401 - pytest fixture
)
from backend.tests.integration.test_stream_reset import PARTIAL, _Client, _StreamScript

pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")


def _history(n: int = 30, size: int = 400) -> LoadedHistory:
    return LoadedHistory(
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"{i:03d}".ljust(size, "x")}
        for i in range(n)
    )


class _Double:
    """A tagged model double recording the history size of every request."""

    def __init__(self, name: str, *, window: int | None, fail: bool = False, answer="ok"):
        self.seen: list[int] = []

        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.seen.append(len(messages) - 1)
            if fail:
                raise ModelHTTPError(status_code=503, model_name=name, body="busy")
            return ModelResponse(parts=[TextPart(answer)])

        async def sfn(messages: list[ModelMessage], info: AgentInfo):
            self.seen.append(len(messages) - 1)
            if fail:
                raise ModelHTTPError(status_code=503, model_name=name, body="busy")
            yield answer

        self.model = FunctionModel(fn, stream_function=sfn, model_name=name)
        tag_model(self.model, ModelLabel(name, name, context_window=window, max_output_tokens=100))


def _tracer():
    rows: list[tuple] = []

    def trace(audit_event_id, sequence, event_type, actor, payload=None, *_rest):
        rows.append((event_type, payload))

    return rows, trace


def _fits(rows):
    return [p for t, p in rows if t == TraceEventType.HISTORY_FIT]


async def _persona_world(db, *, backup: bool):  # noqa: F811
    provider = await _make_provider(db)
    primary = await _make_model(db, provider.id)
    other = await _make_model(db, provider.id)
    user = await _make_role_user(db)
    persona = await make_persona(db, model_id=primary.id)
    if backup:
        await set_persona_backups(db, persona.id, [other.id])
    await connect(db, user.id, persona.id)
    return user, persona, primary, other


@pytest.mark.asyncio
async def test_a_persona_run_fits_a_small_window_and_leaves_a_large_one(db):  # noqa: F811
    user, persona, primary, _ = await _persona_world(db, backup=False)
    results = {}
    for name, window in (("small", 900), ("large", 500_000)):
        double = _Double(name, window=window)
        rows, trace = _tracer()

        async def _resolve(model_id, _db, double=double):
            return double.model

        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.llm.write_trace_event", side_effect=trace),
            patch("backend.agents.llm.write_trace_event_streamed_as"),
        ):
            await PersonaSubagent(persona.id).run(
                user_id=user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                message="the question",
                db=db,
                message_history=_history(),
            )
        results[name] = (double.seen[0], _fits(rows))
    assert results["large"][0] == 30
    assert 0 < results["small"][0] < 30
    (row,) = results["small"][1]
    assert row["call"] == "persona_run" and row["trimmed"] is True
    assert row["messages_sent"] == results["small"][0] and row["messages_available"] == 30
    assert row["room_tokens"] is not None and row["model"] == "small"
    (big,) = results["large"][1]
    assert big["trimmed"] is False and big["messages_sent"] == 30


@pytest.mark.asyncio
async def test_the_personas_backup_with_a_smaller_window_gets_a_shorter_history(db):  # noqa: F811
    user, persona, primary, other = await _persona_world(db, backup=True)
    first = _Double("first", window=500_000, fail=True)
    second = _Double("second", window=900)

    async def _resolve(model_id, _db):
        return first.model if model_id == primary.id else second.model

    rows, trace = _tracer()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.llm.write_trace_event", side_effect=trace),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
    ):
        await PersonaSubagent(persona.id).run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message="the question",
            db=db,
            message_history=_history(),
        )
    assert first.seen[0] == 30
    assert 0 < second.seen[0] < first.seen[0]
    fits = _fits(rows)
    assert [f["model"] for f in fits] == ["first", "second"]
    assert fits[0]["messages_sent"] == 30 and fits[1]["messages_sent"] == second.seen[0]


@pytest.mark.asyncio
async def test_a_continue_fits_its_history_to_the_model(db):  # noqa: F811
    user, persona, *_ = await _persona_world(db, backup=False)
    double = _Double("small", window=900, answer=" more.")

    async def _resolve(model_id, _db):
        return double.model

    async def cb(chunk: str) -> None:
        pass

    rows, trace = _tracer()
    token = _text_chunk_cb.set(cb)
    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.llm.write_trace_event", side_effect=trace),
            patch("backend.agents.llm.write_trace_event_streamed_as"),
        ):
            await PersonaSubagent(persona.id).continue_answer(
                user_id=user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                db=db,
                message_history=_history(),
            )
    finally:
        _text_chunk_cb.reset(token)
    # +1: the carry-on request follows the history as its own request
    assert 0 < double.seen[0] - 1 < 30
    (row,) = _fits(rows)
    assert row["call"] == "continue" and row["trimmed"] is True


@pytest.mark.asyncio
async def test_a_regeneration_fits_to_the_model_that_writes_it():
    first = _StreamScript("first", ["drop"])
    backup = _StreamScript("backup", ["the whole answer, written again"])
    first_model, backup_model = first.model(), backup.model()
    tag_model(first_model, ModelLabel("first", "first", context_window=500_000))
    tag_model(
        backup_model, ModelLabel("backup", "backup", context_window=900, max_output_tokens=100)
    )
    rows, trace = _tracer()
    client = _Client()
    with (
        client,
        patch("backend.agents.llm.write_trace_event", side_effect=trace),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
    ):
        text = await synthesise_tool_calls(
            first_model,
            "what accounts do I have?",
            [],
            message_history=_history(),
            audit_event_id=uuid.uuid4(),
            seq=[0],
            backups=[Backup.of(backup_model)],
            actor="subagent",
        )
    assert text == "the whole answer, written again" and client.resets
    fits = _fits(rows)
    assert [f["call"] for f in fits] == ["synthesis", "regenerate"]
    assert fits[0]["messages_sent"] == 30
    assert fits[1]["messages_sent"] < 30 and fits[1]["model"] == "backup"
    assert PARTIAL  # the partial text is the first model's, never history


@pytest.mark.unattributed_model_calls("prompt capture outside a turn")
@pytest.mark.asyncio
async def test_routing_gets_at_most_the_latest_six_and_a_synthesis_with_a_big_fixed_part_fewer():
    first = SimpleNamespace(id=uuid.uuid4(), name="Finance", description="Money questions")
    second = SimpleNamespace(id=uuid.uuid4(), name="Legal", description="Contracts")
    counts: list[int] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        counts.append(len(messages) - 1)
        return ModelResponse(parts=[ToolCallPart(tool_name="clarify", args={"question": "?"})])

    model = FunctionModel(fn)
    tag_model(model, ModelLabel("sup", "sup", context_window=1500, max_output_tokens=100))
    rows, trace = _tracer()
    with patch("backend.agents.llm.write_trace_event", side_effect=trace):
        routed = await Supervisor()._route(
            model,
            "second question",
            [first, second],
            message_history=_history(),
            audit_event_id=uuid.uuid4(),
            seq=[0],
        )
    assert isinstance(routed, _Clarify)
    assert 0 < counts[0] <= 6  # routing gets the latest 6 at most
    (row,) = _fits(rows)
    assert row["call"] == "routing"

    # The same conversation, a synthesis with a large rendered tool result: the
    # fixed part is bigger, so less history is left.
    from backend.agents.groups.base import SubagentToolCall

    big = SubagentToolCall(
        skill_name="s", mcp_server_name="srv", mcp_tool="t", arguments={}, tool_result="R" * 3000
    )
    synth_counts: list[int] = []

    async def sfn(messages: list[ModelMessage], info: AgentInfo):
        synth_counts.append(len(messages) - 1)
        yield "x"

    synth = FunctionModel(fn, stream_function=sfn)
    tag_model(synth, ModelLabel("sup", "sup", context_window=1500, max_output_tokens=100))
    with patch("backend.agents.llm.write_trace_event"):
        await synthesise_tool_calls(
            synth,
            "second question",
            [big],
            stopped_early=True,
            message_history=_history(),
            audit_event_id=uuid.uuid4(),
            seq=[0],
        )
    assert synth_counts[0] < counts[0]


@pytest.mark.unattributed_model_calls("prompt capture outside a turn")
@pytest.mark.asyncio
async def test_the_guard_is_given_no_history_and_writes_no_history_row():
    counts: list[int] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        counts.append(len(messages))
        return ModelResponse(
            parts=[
                ToolCallPart(tool_name="policy_verdict", args={"allowed": True, "reason": "fine"})
            ]
        )

    policy = EffectivePolicy(
        enabled=True, whitelist="finance", blacklist=None, refusal_message="no"
    )
    rows, trace = _tracer()
    with patch("backend.agents.llm.write_trace_event", side_effect=trace):
        await run_policy_guard(
            "hello", policy, FunctionModel(fn), audit_event_id=uuid.uuid4(), seq=[0]
        )
    assert counts == [1]
    assert _fits(rows) == []


@pytest.mark.asyncio
async def test_a_consulted_personas_nested_run_is_given_no_history(db):  # noqa: F811
    """I5 (memory boundary): the nested run receives the question only, so there
    is nothing to size and no ``history_fit`` row."""
    user, persona, *_ = await _persona_world(db, backup=False)
    double = _Double("nested", window=900)

    async def _resolve(model_id, _db):
        return double.model

    rows, trace = _tracer()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.llm.write_trace_event", side_effect=trace),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
    ):
        await PersonaSubagent(persona.id).run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message="question",
            db=db,
            message_history=None,
            shared_seq_ref=[0],
            shared_position_ref=[0],
        )
    assert double.seen == [0]
    assert _fits(rows) == []


def test_the_row_holds_no_message_text():
    cand = _history(5, 50)
    _msgs, info = HistoryFit(cand).apply(
        FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("x")])),
        agent_chars=0,
        input="q",
    )
    blob = json.dumps(info)
    assert "xxxx" not in blob and "000" not in blob
