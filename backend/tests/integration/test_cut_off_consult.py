"""A consulted persona's answer cut off by its model's output limit:
the consult's result carries a note the OUTER model reads, the nested
run's cut-off never becomes the outer answer's, and the outer answer's own
cut-off is still detected. Real ``PersonaSubagent`` runs over
``FunctionModel``s, the harness of ``test_persona_consult.py``."""

# ruff: noqa: F811

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolReturnPart

from backend.agents.llm import watch_cut_off
from backend.constants import CONSULT_CUT_OFF_NOTE, CONSULT_PERSONA_TOOL_NAME
from backend.db.constants import TraceEventType
from backend.tests.integration.test_persona_consult import (
    _b,
    _build_world,
    _consult,
    _target,
    db,  # noqa: F401 — pytest fixture
)

pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")


def _scripted(w, *, nested_reason: str, outer_reason: str = "stop"):
    outer_seen: list[str] = []
    calls = {"n": 0}

    def outer_fn(messages, info):
        calls["n"] += 1
        if calls["n"] == 1:
            return _consult(_b(w), "what are the margins?")
        for m in messages:
            for p in getattr(m, "parts", []):
                if isinstance(p, ToolReturnPart) and p.tool_name == CONSULT_PERSONA_TOOL_NAME:
                    outer_seen.append(str(p.content))
        return ModelResponse(
            parts=[TextPart("Finance says: see below.")], finish_reason=outer_reason
        )

    def nested_fn(messages, info):
        return ModelResponse(
            parts=[TextPart("Margins were 12% in Q1 and")], finish_reason=nested_reason
        )

    from pydantic_ai.models.function import FunctionModel

    async def _resolve(model_id, _db):
        return FunctionModel(outer_fn if model_id == w.model_a.id else nested_fn)

    return _resolve, outer_seen


async def _run(db, w, resolve):
    rows: list[tuple] = []

    def _trace(audit_event_id, sequence, event_type, actor, payload=None, *_rest):
        rows.append((event_type, payload))

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=resolve),
        patch("backend.agents.llm.write_trace_event", side_effect=_trace),
        patch("backend.agents.llm.write_trace_event_streamed_as", side_effect=_trace),
        watch_cut_off() as outer,
    ):
        result = await w.outer().run(
            user_id=w.user.id,
            audit_event_id=uuid4(),
            sequence=0,
            message="margins?",
            db=db,
            consultable=(_target(w.persona_b),),
        )
    return result, outer.info, rows


@pytest.mark.asyncio
async def test_a_cut_off_consulted_answer_is_marked_for_the_outer_model(db):  # noqa: F811
    w = await _build_world(db)
    resolve, outer_seen = _scripted(w, nested_reason="length")
    result, outer_cut, rows = await _run(db, w, resolve)

    [seen] = outer_seen
    assert seen.startswith("Margins were 12% in Q1 and")
    assert seen.endswith(CONSULT_CUT_OFF_NOTE)
    assert result.calls[0].tool_result == seen
    # The nested answer's cut-off is not the outer answer's.
    assert outer_cut is None
    # It is traced once, for the nested model.
    assert [t for t, _ in rows].count(TraceEventType.ANSWER_CUT_OFF) == 1


@pytest.mark.asyncio
async def test_a_whole_consulted_answer_has_no_note(db):  # noqa: F811
    w = await _build_world(db)
    resolve, outer_seen = _scripted(w, nested_reason="stop")
    _result, outer_cut, rows = await _run(db, w, resolve)
    assert outer_seen == ["Margins were 12% in Q1 and"]
    assert outer_cut is None
    assert TraceEventType.ANSWER_CUT_OFF not in [t for t, _ in rows]


@pytest.mark.asyncio
async def test_the_outer_answer_cut_off_after_a_consult_is_still_detected(db):  # noqa: F811
    w = await _build_world(db)
    resolve, _seen = _scripted(w, nested_reason="stop", outer_reason="length")
    result, outer_cut, _rows = await _run(db, w, resolve)
    assert result.final_text == "Finance says: see below."
    assert outer_cut is not None
