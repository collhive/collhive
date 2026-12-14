"""The resume record of a failed turn and its replay."""

from __future__ import annotations

import json
import uuid

import pytest
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from backend.agents.resume import (
    ResumedCall,
    ResumeState,
    ResumeStateError,
    replay_messages,
    storable,
    strip_read_more_hints,
)
from backend.constants import RESUME_STATE_MAX_CHARS


def _call(i: int = 0, *, server: uuid.UUID | None = None, result=None) -> ResumedCall:
    return ResumedCall(
        tool_name=f"tool_{i}",
        tool_call_id=f"call_{i}",
        mcp_server_id=server or uuid.uuid4(),
        mcp_server_name="Inventory",
        skill_name=None,
        mcp_tool=f"tool_{i}",
        arguments={"n": i},
        result=result if result is not None else {"ok": i},
    )


def _state(*calls: ResumedCall) -> ResumeState:
    return ResumeState(
        persona_id=uuid.uuid4(), skill_id=uuid.uuid4(), calls_made=len(calls) + 1, calls=calls
    )


def test_a_state_round_trips_through_json():
    state = _state(_call(0), _call(1, result="plain text"))
    assert ResumeState.loads(state.dumps()) == state


def test_the_consults_are_the_calls_without_a_server():
    consult = ResumedCall(
        tool_name="consult_persona",
        tool_call_id="c",
        mcp_server_id=None,
        mcp_server_name="Finance",
        skill_name="consult_persona",
        mcp_tool="consult_persona",
        arguments={"persona": "p", "question": "q"},
        result="answer",
    )
    assert _state(_call(0), consult).consults == 1


# A fixed id, not uuid4(): a parametrize id that changes on every collection makes
# pytest-xdist refuse to run ("Different tests were collected between workers").
_A_PERSONA_ID = str(uuid.UUID(int=1))


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        json.dumps({"v": 99, "persona_id": _A_PERSONA_ID, "calls": []}),
        json.dumps({"v": 1, "persona_id": "nope", "calls": []}),
        json.dumps({"v": 1, "persona_id": _A_PERSONA_ID, "calls": [{"tool_name": "x"}]}),
    ],
)
def test_an_unreadable_record_is_refused(text):
    with pytest.raises(ResumeStateError):
        ResumeState.loads(text)


def test_calls_made_never_reads_lower_than_the_calls_kept():
    raw = json.loads(_state(_call(0), _call(1)).dumps())
    raw["calls_made"] = 0
    assert ResumeState.loads(json.dumps(raw)).calls_made == 2


def test_nothing_to_replay_or_too_large_is_not_stored():
    assert storable(_state()) is None
    huge = _state(_call(0, result="x" * (RESUME_STATE_MAX_CHARS + 1)))
    assert storable(huge) is None
    assert storable(_state(_call(0))) is not None


def test_the_replay_is_the_prompt_then_each_call_and_its_return_in_order():
    messages = replay_messages(["the request", "attachment"], (_call(0), _call(1)))
    assert [type(m).__name__ for m in messages] == [
        "ModelRequest",
        "ModelResponse",
        "ModelRequest",
        "ModelResponse",
        "ModelRequest",
    ]
    first = messages[0]
    assert isinstance(first, ModelRequest) and isinstance(first.parts[0], UserPromptPart)
    assert first.parts[0].content == ["the request", "attachment"]
    call, ret = messages[1], messages[2]
    assert isinstance(call, ModelResponse) and isinstance(call.parts[0], ToolCallPart)
    assert (call.parts[0].tool_name, call.parts[0].args, call.parts[0].tool_call_id) == (
        "tool_0",
        {"n": 0},
        "call_0",
    )
    assert isinstance(ret, ModelRequest) and isinstance(ret.parts[0], ToolReturnPart)
    assert ret.parts[0].tool_call_id == "call_0" and ret.parts[0].content == {"ok": 0}


def test_read_more_hints_are_removed_from_a_replayed_result():
    cut = "head…[3.0 KB cut — call read_more with call=c1 to see the rest]…tail"
    assert strip_read_more_hints(cut) == "head…[3.0 KB cut]…tail"
    nested = {"rows": ["a", "… 5 more items (call read_more with call=c2)"], "n": 1}
    assert strip_read_more_hints(nested) == {"rows": ["a", "… 5 more items"], "n": 1}
    messages = replay_messages("q", (_call(0, result=cut),))
    assert "read_more" not in str(messages[2].parts[0].content)
