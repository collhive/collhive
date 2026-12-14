"""The history is fitted per attempt: each model the fallback
engine calls - the first choice, a backup, a regeneration - gets the history
its OWN context window leaves room for, and every call records the characters
it sent (``input_chars``) for the next prompt's calibration. Real pydantic-ai
agents on ``FunctionModel`` doubles; no database, no network."""

from __future__ import annotations

import pytest
from pydantic_ai import Agent, BinaryContent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from backend.agents._history import HistoryFit, LoadedHistory
from backend.agents.llm import (
    Backup,
    run_agent_streaming_fallback,
    run_agent_with_retry_fallback,
)
from backend.providers.labels import ModelLabel, tag_model

pytestmark = pytest.mark.unattributed_model_calls("engine test: no turn, no trace")


def _history(n: int = 30, size: int = 400) -> list[dict]:
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"{i:03d}".ljust(size, "x")}
        for i in range(n)
    ]


class _Recorder:
    """A model double: records how many history messages it was sent."""

    def __init__(self, *, window: int | None, fail: bool = False, max_output: int | None = 100):
        self.seen: list[int] = []
        self.fail = fail

        def fn(messages, info):
            # the last request is the prompt itself; the rest is history
            self.seen.append(len(messages) - 1)
            if self.fail:
                raise ModelHTTPError(400, "double", {"error": "no"})
            return ModelResponse(parts=[TextPart(content="ok")])

        async def stream_fn(messages, info):
            self.seen.append(len(messages) - 1)
            if self.fail:
                raise ModelHTTPError(400, "double", {"error": "no"})
            yield "ok"

        self.model = FunctionModel(fn, stream_function=stream_fn, model_name="double")
        tag_model(
            self.model,
            ModelLabel("double", "double", context_window=window, max_output_tokens=max_output),
        )


@pytest.mark.asyncio
async def test_a_backup_with_a_smaller_window_gets_a_shorter_history():
    first = _Recorder(window=200_000, fail=True)
    backup = _Recorder(window=700)
    agent = Agent(first.model, output_type=str, instructions="be brief")
    await run_agent_with_retry_fallback(
        agent,
        "the question",
        backups=[Backup.of(backup.model)],
        history_fit=HistoryFit(LoadedHistory(_history())),
    )
    assert first.seen == [30]  # the whole candidate: a big window
    assert 0 < backup.seen[0] < 30  # the backup's own, smaller room
    assert backup.seen[0] <= (700 - 100) // 100


@pytest.mark.asyncio
async def test_the_streaming_walk_fits_each_attempt_too():
    first = _Recorder(window=200_000, fail=True)
    backup = _Recorder(window=700)
    agent = Agent(first.model, output_type=str, instructions="be brief")
    await run_agent_streaming_fallback(
        agent,
        "the question",
        backups=[Backup.of(backup.model)],
        history_fit=HistoryFit(LoadedHistory(_history())),
    )
    assert first.seen == [30]
    assert 0 < backup.seen[0] < 30


@pytest.mark.asyncio
async def test_no_window_recorded_sends_the_whole_candidate():
    only = _Recorder(window=None)
    agent = Agent(only.model, output_type=str, instructions="be brief")
    await run_agent_with_retry_fallback(
        agent, "q", history_fit=HistoryFit(LoadedHistory(_history()))
    )
    assert only.seen == [30]


@pytest.mark.asyncio
async def test_a_fixed_part_that_is_bigger_leaves_less_history():
    small = _Recorder(window=2000)
    big = _Recorder(window=2000)
    cand = LoadedHistory(_history())
    await run_agent_with_retry_fallback(
        Agent(small.model, output_type=str, instructions="x"), "q", history_fit=HistoryFit(cand)
    )
    await run_agent_with_retry_fallback(
        Agent(big.model, output_type=str, instructions="x" * 4000),
        "q",
        history_fit=HistoryFit(cand),
    )
    assert big.seen[0] < small.seen[0]


@pytest.mark.asyncio
async def test_the_ratio_the_candidate_carries_sizes_the_estimate():
    cand = LoadedHistory(_history())
    cand.chars_per_token = 2.0  # twice the tokens per message
    four = _Recorder(window=2000)
    two = _Recorder(window=2000)
    await run_agent_with_retry_fallback(
        Agent(four.model, output_type=str, instructions="x"),
        "q",
        history_fit=HistoryFit(LoadedHistory(_history())),
    )
    await run_agent_with_retry_fallback(
        Agent(two.model, output_type=str, instructions="x"), "q", history_fit=HistoryFit(cand)
    )
    assert two.seen[0] < four.seen[0]


@pytest.mark.asyncio
async def test_the_suffix_always_follows_the_fitted_history():
    only = _Recorder(window=800)
    tail = (ModelRequest.user_text_prompt("replayed"),)
    await run_agent_with_retry_fallback(
        Agent(only.model, output_type=str, instructions="x"),
        "q",
        history_fit=HistoryFit(LoadedHistory(_history()), suffix=tail),
    )
    # fitted history + the one replayed message (the prompt is the last request)
    assert only.seen[0] >= 1


# -- input_chars -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_input_chars_is_recorded_per_call_and_counts_prompt_tools_history_and_input():
    only = _Recorder(window=None)
    agent = Agent(only.model, output_type=str, instructions="12345")

    @agent.tool_plain
    def lookup(city: str) -> str:
        """Find a city."""
        return city

    usage: list[dict] = []
    cand = LoadedHistory(_history(4, 100))
    await run_agent_with_retry_fallback(
        agent, "abcdefghij", history_fit=HistoryFit(cand), usage_out=usage
    )
    (entry,) = usage
    assert entry["input_chars"] >= 5 + 10 + 400  # prompt + input + history, plus the tool schema
    assert entry["input_chars"] > 5 + 10 + 400
    assert "carried_attachments" not in entry


@pytest.mark.asyncio
async def test_attachment_bytes_are_not_counted_and_the_call_is_marked():
    only = _Recorder(window=None)
    agent = Agent(only.model, output_type=str, instructions="")
    plain: list[dict] = []
    with_file: list[dict] = []
    await run_agent_with_retry_fallback(agent, "hello", usage_out=plain)
    await run_agent_with_retry_fallback(
        agent,
        ["hello", BinaryContent(data=b"x" * 5000, media_type="image/png")],
        usage_out=with_file,
    )
    assert with_file[0]["input_chars"] == plain[0]["input_chars"]
    assert with_file[0]["carried_attachments"] is True


@pytest.mark.asyncio
async def test_the_streaming_call_records_input_chars_too():
    only = _Recorder(window=None)
    agent = Agent(only.model, output_type=str, instructions="12345")
    usage: list[dict] = []
    await run_agent_streaming_fallback(
        agent, "abcdefghij", history_fit=HistoryFit(LoadedHistory(_history(2, 50))), usage_out=usage
    )
    assert usage[0]["input_chars"] >= 5 + 10 + 100


@pytest.mark.asyncio
async def test_a_plain_message_history_still_works_and_is_counted():
    only = _Recorder(window=None)
    agent = Agent(only.model, output_type=str, instructions="")
    usage: list[dict] = []
    from backend.agents._history import to_pydantic_ai_history

    await run_agent_with_retry_fallback(
        agent, "q", message_history=to_pydantic_ai_history(_history(2, 60)), usage_out=usage
    )
    assert only.seen == [2]
    assert usage[0]["input_chars"] >= 120


# -- the history_fit trace row ---------------------------------------------------


@pytest.fixture
def traced(monkeypatch):
    rows: list[tuple] = []

    def fake(audit_event_id, sequence, event_type, actor, payload):
        rows.append((sequence, str(event_type), actor, payload))

    monkeypatch.setattr("backend.agents.llm.write_trace_event", fake)
    monkeypatch.setattr("backend.agents.llm.write_trace_event_streamed_as", lambda *a, **k: None)
    return rows


def _fit_rows(rows):
    return [r[3] for r in rows if r[1] == "history_fit"]


@pytest.mark.asyncio
async def test_one_history_fit_row_per_attempt_with_the_numbers_of_each(traced):
    import uuid

    first = _Recorder(window=200_000, fail=True)
    backup = _Recorder(window=700)
    agent = Agent(first.model, output_type=str, instructions="be brief")
    seq = [0]
    await run_agent_with_retry_fallback(
        agent,
        "the question",
        backups=[Backup.of(backup.model)],
        history_fit=HistoryFit(LoadedHistory(_history()), kind="persona_run"),
        audit_event_id=uuid.uuid4(),
        seq=seq,
    )
    rows = _fit_rows(traced)
    assert len(rows) == 2
    big, small = rows
    assert big["call"] == "persona_run"
    assert (big["messages_sent"], big["messages_available"], big["trimmed"]) == (30, 30, False)
    assert big["room_tokens"] > 100_000
    assert small["messages_sent"] == backup.seen[0] < 30
    assert small["trimmed"] is True and small["messages_available"] == 30
    assert small["room_tokens"] < 700
    assert small["estimated_tokens"] <= small["room_tokens"]
    assert small["ratio"] == 4.0 and small["ratio_source"] == "default"
    assert small["model"] == "double"
    # sequence numbers advance by one per row written
    assert seq[0] >= 2


@pytest.mark.asyncio
async def test_room_is_null_when_the_model_has_no_window_and_the_row_holds_no_text(traced):
    import json
    import uuid

    only = _Recorder(window=None)
    cand = LoadedHistory(_history(3, 50))
    cand.chars_per_token = 3.0
    cand.ratio_measured = True
    await run_agent_with_retry_fallback(
        Agent(only.model, output_type=str, instructions="x"),
        "q",
        history_fit=HistoryFit(cand),
        audit_event_id=uuid.uuid4(),
        seq=[0],
    )
    (row,) = _fit_rows(traced)
    assert row["room_tokens"] is None
    assert row["ratio"] == 3.0 and row["ratio_source"] == "measured"
    blob = json.dumps(row)
    assert "xxxx" not in blob and "000" not in blob.replace("0.0", "")


@pytest.mark.asyncio
async def test_the_streaming_walk_writes_the_row_too(traced):
    import uuid

    only = _Recorder(window=None)
    await run_agent_streaming_fallback(
        Agent(only.model, output_type=str, instructions="x"),
        "q",
        history_fit=HistoryFit(LoadedHistory(_history(2, 50)), kind="continue"),
        audit_event_id=uuid.uuid4(),
        seq=[0],
    )
    assert [r["call"] for r in _fit_rows(traced)] == ["continue"]


@pytest.mark.asyncio
async def test_a_call_with_no_history_fit_writes_no_row(traced):
    import uuid

    only = _Recorder(window=None)
    await run_agent_with_retry_fallback(
        Agent(only.model, output_type=str, instructions="x"),
        "q",
        audit_event_id=uuid.uuid4(),
        seq=[0],
    )
    assert _fit_rows(traced) == []


# -- tool schemas are part of the fixed part --------------------------------------


def _agent_with_tool(model, *, description_pad: str = ""):
    agent = Agent(model, output_type=str, instructions="12345")

    @agent.tool_plain
    def lookup(city: str) -> str:
        return city

    lookup_tool = agent._function_toolset.tools["lookup"]
    lookup_tool.description = "Find a city." + description_pad
    return agent


@pytest.mark.asyncio
async def test_a_tool_adds_exactly_its_name_description_and_schema_to_input_chars():
    import json

    with_tool: list[dict] = []
    without: list[dict] = []
    a = _Recorder(window=None)
    await run_agent_with_retry_fallback(
        _agent_with_tool(a.model), "abcdefghij", usage_out=with_tool
    )
    b = _Recorder(window=None)
    await run_agent_with_retry_fallback(
        Agent(b.model, output_type=str, instructions="12345"), "abcdefghij", usage_out=without
    )
    schema = {
        "additionalProperties": False,
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
        "type": "object",
    }
    expected = len("lookup") + len("Find a city.") + len(json.dumps(schema))
    assert with_tool[0]["input_chars"] - without[0]["input_chars"] == expected


@pytest.mark.asyncio
async def test_an_agent_with_large_tool_schemas_keeps_fewer_messages_on_the_same_window():
    plain = _Recorder(window=2500)
    heavy = _Recorder(window=2500)
    cand = LoadedHistory(_history())
    await run_agent_with_retry_fallback(
        _agent_with_tool(plain.model), "q", history_fit=HistoryFit(cand)
    )
    await run_agent_with_retry_fallback(
        _agent_with_tool(heavy.model, description_pad="d" * 6000), "q", history_fit=HistoryFit(cand)
    )
    assert 0 < heavy.seen[0] < plain.seen[0]
