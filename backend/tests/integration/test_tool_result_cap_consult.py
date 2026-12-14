"""The tool-result cap on ``consult_persona``: a consulted persona's answer is capped
like any tool result (at the limit of the model that consulted), the call
record carries the full answer and the cut one, the ``persona_consulted``
row carries the sizes-only marker, and ``read_more`` pages through the answer
without consulting again."""

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import FunctionModel

from backend.constants import CONSULT_PERSONA_TOOL_NAME, TOOL_RESULT_AUTO_NO_WINDOW_CHARS
from backend.db.constants import TraceEventType
from backend.providers.labels import ModelLabel, tag_model
from backend.tests.fixtures.persona_access import connect
from backend.tests.integration.test_persona_consult import (
    _build_world,
    _consult,
    _drain_background_tasks,
    _make_persona,
    _target,
    _trace_events,
)
from backend.tests.integration.test_persona_consult import db as _consult_db

db = _consult_db  # the same per-test transactional session fixture

_LONG_ANSWER = "The quarterly figures are as follows. " * 2_000  # ~76 KB


@pytest.mark.asyncio
async def test_a_consulted_answer_is_capped_and_read_more_pages_through_it(db):
    w = await _build_world(db)
    tone = await _make_persona(db, "Tone", w.model_b.id, prompt="You write long answers.")
    await connect(db, w.user.id, tone.id)

    outer_seen: list[tuple[list, set[str]]] = []
    script = [
        _consult(str(tone.id), "write the report"),
        _read_more_call("c1", 0),
        ModelResponse(parts=[TextPart(content="relayed")]),
    ]

    def outer_fn(messages, info):
        outer_seen.append((list(messages), {t.name for t in info.function_tools}))
        return script[len(outer_seen) - 1]

    nested_calls = 0

    def nested_fn(messages, info):
        nonlocal nested_calls
        nested_calls += 1
        return ModelResponse(parts=[TextPart(content=_LONG_ANSWER)])

    outer = FunctionModel(outer_fn)
    tag_model(outer, ModelLabel("outer", "outer", None, tool_result_chars=4_000))

    async def _resolve(model_id, _db):
        return outer if model_id == w.model_a.id else FunctionModel(nested_fn)

    audit_event_id = uuid4()
    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        result = await w.outer().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="report please",
            db=db,
            consultable=(_target(tone),),
        )
    await _drain_background_tasks()

    # The outer model was sent the answer cut to ITS limit, with the marker.
    consult_return = _returns(outer_seen[1][0])[0]
    assert len(consult_return) <= 4_000
    assert "KB cut — call read_more with call=c1 to see the rest" in consult_return
    # ...and read_more was offered only from then on; the consult ran once.
    assert CONSULT_PERSONA_TOOL_NAME in outer_seen[0][1] and "read_more" not in outer_seen[0][1]
    assert "read_more" in outer_seen[1][1]
    assert nested_calls == 1
    page = _returns(outer_seen[2][0])[1]
    assert page.startswith("[chars 0-") and len(page) <= 4_000
    assert _LONG_ANSWER.startswith(page.split("\n")[1][:200])
    # The call record carries the full answer and the cut version.
    consult_call = result.calls[0]
    assert consult_call.tool_result == _LONG_ANSWER
    assert consult_call.cut is not None and consult_call.cut.full_chars == len(_LONG_ANSWER)
    assert consult_call.model_result == consult_return
    # The persona_consulted row carries the sizes-only marker.
    consulted = [
        e.payload
        for e in await _trace_events(db, audit_event_id)
        if e.event_type == TraceEventType.PERSONA_CONSULTED.value
    ]
    assert "model_cut" not in consulted[0]  # started
    assert consulted[-1]["model_cut"] == consult_call.cut.payload()
    assert _LONG_ANSWER not in str(consulted)


@pytest.mark.asyncio
async def test_a_short_consulted_answer_is_not_cut(db):
    w = await _build_world(db)
    tone = await _make_persona(db, "Tone", w.model_b.id)
    await connect(db, w.user.id, tone.id)
    seen: list[set[str]] = []

    def outer_fn(messages, info):
        seen.append({t.name for t in info.function_tools})
        if len(seen) == 1:
            return _consult(str(tone.id), "hi")
        return ModelResponse(parts=[TextPart(content="ok")])

    async def _resolve(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        return FunctionModel(lambda m, i: ModelResponse(parts=[TextPart(content="short")]))

    audit_event_id = uuid4()
    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        result = await w.outer().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="hi",
            db=db,
            consultable=(_target(tone),),
        )
    await _drain_background_tasks()
    assert result.calls[0].cut is None
    assert all("read_more" not in names for names in seen)
    assert len("short") < TOOL_RESULT_AUTO_NO_WINDOW_CHARS


def _read_more_call(call: str, start: int) -> ModelResponse:
    from pydantic_ai.messages import ToolCallPart

    return ModelResponse(
        parts=[ToolCallPart(tool_name="read_more", args={"call": call, "from": start})]
    )


def _returns(messages) -> list[str]:
    return [
        str(p.content)
        for m in messages
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, ToolReturnPart)
    ]


@pytest.mark.asyncio
async def test_a_consulted_answer_is_recorded_for_compaction(db):
    """The consult result is registered with the answer's memory,
    so it can be stubbed like any tool result."""
    from backend.agents.tool_result_cap import ToolResultCap

    w = await _build_world(db)
    tone = await _make_persona(db, "Tone", w.model_b.id)
    await connect(db, w.user.id, tone.id)
    seen = []

    def outer_fn(messages, info):
        seen.append(1)
        if len(seen) == 1:
            return _consult(str(tone.id), "hi")
        return ModelResponse(parts=[TextPart(content="ok")])

    async def _resolve(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        return FunctionModel(lambda m, i: ModelResponse(parts=[TextPart(content="short")]))

    tools: list[str] = []
    real = ToolResultCap.note_sent

    def spy(self, tool_call_id, tool, outcome, **kwargs):
        tools.append(tool)
        return real(self, tool_call_id, tool, outcome, **kwargs)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch.object(ToolResultCap, "note_sent", spy),
    ):
        await w.outer().run(
            user_id=w.user.id,
            audit_event_id=uuid4(),
            sequence=0,
            message="hi",
            db=db,
            consultable=(_target(tone),),
        )
    await _drain_background_tasks()
    assert CONSULT_PERSONA_TOOL_NAME in tools
