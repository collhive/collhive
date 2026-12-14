"""Compacting old tool results inside one answer.

The planner is exercised on synthetic pydantic-ai messages with a real
``ToolResultCap`` (the memory behind ``read_more``): which results are eligible
(old, already answered, never the 2 newest, never the current round, never one
that came with an image), when compaction starts (60% of the called model's
window, by estimate), in which order (oldest first, only until back under),
and that a stub is always readable by ``read_more`` for the rest of the answer.
The real tool loop is ``integration/test_tool_loop_compaction.py``.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic_ai import BinaryContent
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from backend.agents.tool_loop_compaction import ToolLoopCompactor, compact_stub_text
from backend.agents.tool_result_cap import ToolResultCap, result_text
from backend.constants import (
    READ_MORE_MAX_STORED_RESULTS,
    TOOL_LOOP_COMPACT_CONTEXT_SHARE,
    TOOL_LOOP_COMPACT_KEEP_NEWEST,
)
from backend.db.constants import TraceEventType
from backend.providers.labels import ModelLabel, tag_model

LIMIT = 100_000  # no result below is cut unless a test says so


def _model(window: int | None):
    model = SimpleNamespace(model_name="m")
    tag_model(model, ModelLabel("M", "m", None, tool_result_chars=LIMIT, context_window=window))
    return model


def _ctx(window: int | None):
    return SimpleNamespace(model=_model(window))


def _loop(cap: ToolResultCap, values: list, *, tool: str = "peek", limit: int = LIMIT):
    """The messages of a tool loop that made len(values) calls, ending with the
    request that carries the last result (the one the model has not answered)."""
    messages: list = [ModelRequest(parts=[UserPromptPart(content="go")])]
    for i, value in enumerate(values):
        call_id = f"id{i}"
        outcome = cap.apply(value, limit)
        cap.note_sent(call_id, tool, outcome)
        messages.append(
            ModelResponse(parts=[ToolCallPart(tool_name=tool, args={"n": i}, tool_call_id=call_id)])
        )
        messages.append(
            ModelRequest(
                parts=[ToolReturnPart(tool_name=tool, content=outcome.value, tool_call_id=call_id)]
            )
        )
    return messages


def _returns(messages: list) -> list[ToolReturnPart]:
    return [
        p
        for m in messages
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, ToolReturnPart)
    ]


def _stubbed(messages: list) -> list[int]:
    return [
        i
        for i, p in enumerate(_returns(messages))
        if isinstance(p.content, str) and p.content.startswith("Output of `")
    ]


@pytest.fixture
def traces():
    rows: list[tuple] = []

    def record(audit_event_id, sequence, event_type, actor, payload=None):
        rows.append((sequence, event_type, actor, payload))

    with patch("backend.agents.tool_loop_compaction.write_trace_event", side_effect=record):
        yield rows


def _compactor(cap: ToolResultCap, traces_on: bool = True, **kwargs) -> ToolLoopCompactor:
    return ToolLoopCompactor(
        cap,
        audit_event_id=uuid.uuid4() if traces_on else None,
        seq_ref=[10] if traces_on else None,
        **kwargs,
    )


# 8 results of 4,000 characters = 1,000 tokens each at 4 characters per token.
def _eight(cap: ToolResultCap):
    return _loop(cap, [chr(97 + i) * 4000 for i in range(8)])


# --- the constants ----------


def test_the_threshold_is_sixty_percent_and_the_two_newest_results_are_kept():
    assert TOOL_LOOP_COMPACT_CONTEXT_SHARE == 0.6
    assert TOOL_LOOP_COMPACT_KEEP_NEWEST == 2


# --- when compaction starts ----------


@pytest.mark.asyncio
async def test_a_model_with_no_recorded_window_is_never_compacted(traces):
    cap = ToolResultCap()
    messages = _eight(cap)
    out = await _compactor(cap)(_ctx(None), messages)
    assert _stubbed(out) == []
    assert traces == []
    assert not cap.has_cuts


@pytest.mark.asyncio
async def test_under_sixty_percent_nothing_is_compacted(traces):
    cap = ToolResultCap()
    messages = _eight(cap)
    # ~8,010 tokens against a 14,000 window: 57%.
    out = await _compactor(cap)(_ctx(14_000), messages)
    assert _stubbed(out) == []
    assert traces == []


@pytest.mark.asyncio
async def test_past_sixty_percent_the_oldest_results_are_stubbed_until_back_under(traces):
    cap = ToolResultCap()
    messages = _eight(cap)
    # ~8,010 tokens against 10,000: threshold 6,000. Each stub saves ~975 tokens, so
    # three oldest results go (5,085) and no more - not the fourth.
    out = await _compactor(cap)(_ctx(10_000), messages)
    assert _stubbed(out) == [0, 1, 2]
    assert [r[1] for r in traces] == [TraceEventType.TOOL_RESULT_COMPACTED] * 3
    # The others are untouched.
    assert [p.content for p in _returns(out)[3:]] == [chr(97 + i) * 4000 for i in range(3, 8)]


@pytest.mark.asyncio
async def test_the_window_of_the_called_model_decides(traces):
    cap = ToolResultCap()
    big = await _compactor(cap)(_ctx(1_000_000), _eight(cap))
    assert _stubbed(big) == []
    cap2 = ToolResultCap()
    small = await _compactor(cap2)(_ctx(10_000), _eight(cap2))
    assert _stubbed(small) != []


# --- which results are eligible ----------


@pytest.mark.asyncio
async def test_the_two_newest_results_and_the_current_round_are_never_stubbed(traces):
    cap = ToolResultCap()
    messages = _eight(cap)
    # A window so small that everything is over: still only the old six may go.
    out = await _compactor(cap)(_ctx(100), messages)
    assert _stubbed(out) == [0, 1, 2, 3, 4, 5]
    assert [p.content for p in _returns(out)[6:]] == ["g" * 4000, "h" * 4000]


@pytest.mark.asyncio
async def test_a_result_the_model_has_not_answered_is_not_eligible(traces):
    cap = ToolResultCap()
    # Four results, then the model's request for a fifth round has not happened:
    # with KEEP_NEWEST=2 only ids 0 and 1 are old, and they were answered.
    messages = _loop(cap, ["a" * 4000, "b" * 4000, "c" * 4000, "d" * 4000])
    out = await _compactor(cap)(_ctx(100), messages)
    assert _stubbed(out) == [0, 1]


@pytest.mark.asyncio
async def test_several_results_in_the_current_round_all_stay(traces):
    cap = ToolResultCap()
    messages: list = [ModelRequest(parts=[UserPromptPart(content="go")])]
    parts = []
    calls = []
    for i in range(6):
        outcome = cap.apply(chr(97 + i) * 4000, LIMIT)
        cap.note_sent(f"id{i}", "peek", outcome)
        calls.append(ToolCallPart(tool_name="peek", args={"n": i}, tool_call_id=f"id{i}"))
        parts.append(ToolReturnPart(tool_name="peek", content=outcome.value, tool_call_id=f"id{i}"))
    # One model response made all six calls; the next request carries all six.
    messages += [ModelResponse(parts=calls), ModelRequest(parts=parts)]
    out = await _compactor(cap)(_ctx(100), messages)
    assert _stubbed(out) == []


@pytest.mark.asyncio
async def test_a_return_the_cap_never_saw_is_left_alone(traces):
    cap = ToolResultCap()
    messages = _eight(cap)
    # id1 stands for a result recorded nowhere (e.g. a `read_more` page).
    cap._sent.pop("id1")
    out = await _compactor(cap)(_ctx(100), messages)
    assert _stubbed(out) == [0, 2, 3, 4, 5]


@pytest.mark.asyncio
async def test_a_result_that_came_with_an_image_is_never_stubbed(traces):
    cap = ToolResultCap()
    messages = _eight(cap)
    # The request that carried id2 also carried the tool's image.
    request = messages[1 + 2 * 2 + 1]
    assert isinstance(request, ModelRequest)
    request.parts.append(
        UserPromptPart(content=["image", BinaryContent(data=b"\x89PNG", media_type="image/png")])
    )
    out = await _compactor(cap)(_ctx(100), messages)
    assert _stubbed(out) == [0, 1, 3, 4, 5]
    assert any(
        isinstance(c, BinaryContent)
        for m in out
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, UserPromptPart) and not isinstance(p.content, str)
        for c in p.content
    )


@pytest.mark.asyncio
async def test_the_ask_user_answers_are_never_stubbed(traces):
    cap = ToolResultCap()
    messages = _loop(cap, ["a" * 4000, "choice" * 700, "c" * 4000, "d" * 4000, "e" * 4000, "f"])
    cap._sent["id1"].tool = "ask_user"
    out = await _compactor(cap)(_ctx(100), messages)
    assert 1 not in _stubbed(out)
    assert _stubbed(out) == [0, 2, 3]


@pytest.mark.asyncio
async def test_a_result_shorter_than_its_stub_is_left_as_it_is(traces):
    cap = ToolResultCap()
    messages = _loop(cap, ["ok", "b" * 4000, "c" * 4000, "d" * 4000, "e" * 4000, "f" * 4000])
    out = await _compactor(cap)(_ctx(100), messages)
    assert _returns(out)[0].content == "ok"
    assert _stubbed(out) == [1, 2, 3]


# --- the stub ----------


@pytest.mark.asyncio
async def test_an_uncut_result_is_stored_and_the_stub_points_at_it(traces):
    cap = ToolResultCap()
    messages = _loop(cap, [{"rows": ["r" * 100] * 50}] + ["b" * 4000] * 5)
    original = result_text(_returns(messages)[0].content)
    out = await _compactor(cap)(_ctx(100), messages)
    stub = _returns(out)[0].content
    assert stub == compact_stub_text("peek", len(original), "c1")
    assert stub.startswith("Output of `peek`, ")
    assert "already read" in stub and "read_more with call=c1" in stub
    # read_more shows it again, from memory, in full.
    page = cap.read("c1", 0, None, 100_000)
    assert page.split("\n", 1)[1].rsplit("\n", 1)[0] == original
    assert cap.has_cuts  # so `read_more` is offered from now on


@pytest.mark.asyncio
async def test_a_cut_result_is_stubbed_with_the_id_of_its_cut(traces):
    cap = ToolResultCap()
    values = ["a" * 50_000] + ["b" * 3000] * 5
    messages = _loop(cap, values, limit=8000)
    assert "call=c1" in _returns(messages)[0].content  # the cut marker, id c1
    out = await _compactor(cap)(_ctx(100), messages)
    assert "read_more with call=c1" in _returns(out)[0].content
    assert "49" in _returns(out)[0].content or "48" in _returns(out)[0].content  # ~49 KB full
    assert cap.stored("c1").text == "a" * 50_000  # the same stored full result


@pytest.mark.asyncio
async def test_a_cut_result_whose_full_text_was_evicted_is_not_eligible(traces):
    cap = ToolResultCap()
    values = ["a" * 5000] + ["b" * 3000] * (READ_MORE_MAX_STORED_RESULTS + 6)
    messages = _loop(cap, values, limit=1000)  # every result is cut: c1..cN
    assert cap.stored("c1") is None  # dropped: only the last 32 are kept
    out = await _compactor(cap)(_ctx(100), messages)
    stubbed = _stubbed(out)
    assert 0 not in stubbed and 1 not in stubbed
    # Every stub that was made reads: its id is still stored.
    for i in stubbed:
        call_id = _returns(out)[i].content.split("call=")[1].split(" ")[0].rstrip(".")
        assert cap.stored(call_id) is not None


@pytest.mark.asyncio
async def test_a_stubbed_result_is_never_evicted_by_later_cuts(traces):
    cap = ToolResultCap()
    messages = _loop(cap, ["a" * 4000] * 6)
    out = await _compactor(cap)(_ctx(100), messages)
    stub_ids = {
        p.content.split("call=")[1].split(" ")[0].rstrip(".")
        for p in _returns(out)
        if isinstance(p.content, str) and p.content.startswith("Output of `")
    }
    assert stub_ids
    # Many more cut results follow in the same answer...
    for _ in range(READ_MORE_MAX_STORED_RESULTS * 2):
        cap.apply("z" * 5000, 1000)
    # ...the stubs still point at something.
    for call_id in stub_ids:
        assert cap.stored(call_id) is not None
        cap.read(call_id, 0, None, 100_000)


@pytest.mark.asyncio
async def test_a_second_pass_changes_nothing_and_writes_no_second_row(traces):
    cap = ToolResultCap()
    compactor = _compactor(cap)
    once = await compactor(_ctx(10_000), _eight(cap))
    rows = len(traces)
    again = await compactor(_ctx(10_000), once)
    assert _stubbed(again) == _stubbed(once) == [0, 1, 2]
    assert len(traces) == rows


# --- the trace row ----------


@pytest.mark.asyncio
async def test_each_stub_writes_one_row_with_ids_names_and_sizes_but_no_content(traces):
    cap = ToolResultCap()
    messages = _loop(cap, ["SECRET-" + "a" * 4000] + ["b" * 4000] * 5)
    compactor = _compactor(cap)
    await compactor(_ctx(100), messages)
    first = traces[0]
    assert first[1] is TraceEventType.TOOL_RESULT_COMPACTED
    assert first[2] == "subagent"
    payload = first[3]
    assert payload["tool"] == "peek"
    assert payload["tool_call_id"] == "id0"
    assert payload["call"] == "c1"
    assert payload["full_chars"] == 4007
    assert payload["sent_chars"] == 4007
    assert payload["stub_chars"] < payload["full_chars"]
    assert "SECRET" not in json.dumps(payload) and "aaaa" not in json.dumps(payload)
    assert compactor.compacted == len(traces)


@pytest.mark.asyncio
async def test_without_a_trace_sink_stubbing_still_works():
    cap = ToolResultCap()
    out = await _compactor(cap, traces_on=False)(_ctx(100), _eight(cap))
    assert _stubbed(out) == [0, 1, 2, 3, 4, 5]


# --- would_compact (what offers read_more before the first stub) ----------


def test_would_compact_is_true_exactly_when_the_pass_would_stub_something(traces):
    cap = ToolResultCap()
    messages = _eight(cap)
    compactor = _compactor(cap)
    assert compactor.would_compact(messages, _model(10_000)) is True
    assert compactor.would_compact(messages, _model(1_000_000)) is False
    assert compactor.would_compact(messages, _model(None)) is False
    assert traces == [] and not cap.has_cuts  # a question, not an action


# --- a replayed answer (Continue) ----------


@pytest.mark.asyncio
async def test_replayed_results_are_stored_for_read_more_and_compacted_like_live_ones(traces):
    cap = ToolResultCap()
    messages: list = [ModelRequest(parts=[UserPromptPart(content="go")])]
    for i in range(8):
        cap.note_replayed(f"id{i}", "peek", chr(97 + i) * 4000)
        messages.append(
            ModelResponse(parts=[ToolCallPart(tool_name="peek", args={}, tool_call_id=f"id{i}")])
        )
        messages.append(
            ModelRequest(
                parts=[
                    ToolReturnPart(
                        tool_name="peek", content=chr(97 + i) * 4000, tool_call_id=f"id{i}"
                    )
                ]
            )
        )
    out = await _compactor(cap)(_ctx(10_000), messages)
    assert _stubbed(out) == [0, 1, 2]
    call_id = _returns(out)[0].content.split("call=")[1].split(" ")[0].rstrip(".")
    assert "a" * 4000 in cap.read(call_id, 0, None, 100_000)


@pytest.mark.parametrize("window", [0, -5])
@pytest.mark.asyncio
async def test_a_zero_or_negative_window_is_the_same_as_none(traces, window):
    cap = ToolResultCap()
    out = await _compactor(cap)(_ctx(window), _eight(cap))
    assert _stubbed(out) == []
    assert traces == []


@pytest.mark.asyncio
async def test_a_replayed_result_keeps_its_redacted_bit_through_the_stub(traces):
    cap = ToolResultCap()
    messages: list = [ModelRequest(parts=[UserPromptPart(content="go")])]
    for i in range(6):
        cap.note_replayed(f"id{i}", "peek", "a" * 4000, redacted=(i == 0))
        messages.append(
            ModelResponse(parts=[ToolCallPart(tool_name="peek", args={}, tool_call_id=f"id{i}")])
        )
        messages.append(
            ModelRequest(
                parts=[ToolReturnPart(tool_name="peek", content="a" * 4000, tool_call_id=f"id{i}")]
            )
        )
    out = await _compactor(cap)(_ctx(100), messages)
    ids = [p.content.split("call=")[1].split(" ")[0].rstrip(".") for p in _returns(out)[:2]]
    assert cap.stored(ids[0]).redacted is True
    assert cap.stored(ids[1]).redacted is False


@pytest.mark.asyncio
async def test_read_more_pages_do_not_count_among_the_two_newest_results(traces):
    cap = ToolResultCap()
    messages = _loop(cap, ["a" * 4000] * 4)
    # The model then read a page: its call and return come last.
    messages.append(
        ModelResponse(parts=[ToolCallPart(tool_name="read_more", args={}, tool_call_id="rm")])
    )
    messages.append(
        ModelRequest(
            parts=[ToolReturnPart(tool_name="read_more", content="page", tool_call_id="rm")]
        )
    )
    out = await _compactor(cap)(_ctx(100), messages)
    # The two newest REAL results (ids 2 and 3) stay; the page is not one of them.
    assert _stubbed(out) == [0, 1]
