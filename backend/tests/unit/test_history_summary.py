"""``HistoryFit.prepare``: the rolling summary inside the per-attempt fit.

A fake summary handle stands in for ``RollingSummary`` (its database work is
covered in ``backend/tests/integration/test_rolling_summary.py``): these tests
pin WHEN a summary update is asked for, what it is asked to cover, how the
summary counts in the fit and that routing, the guard and a switched-off setting
get exactly what they got before.
"""

from __future__ import annotations

import pytest
from pydantic_ai.messages import ModelRequest, UserPromptPart

from backend.agents._history import (
    SUMMARY_CALL_KINDS,
    HistoryFit,
    LoadedHistory,
    summary_block,
)
from backend.providers.labels import ModelLabel, tag_model

RATIO = 4.0


class _Model:
    model_name = "double"


def _model(window: int | None = 100_000, out: int = 100) -> _Model:
    m = _Model()
    tag_model(m, ModelLabel("double", "double", context_window=window, max_output_tokens=out))
    return m


class FakeSummary:
    """Records ``update`` calls; ``result`` is the text it writes (``None``: it fails)."""

    def __init__(self, *, text=None, through=None, enabled=True, result="NEW SUMMARY"):
        self.enabled = enabled
        self.text = text
        self.through = through
        self.max_tokens = 2000
        self.result = result
        self.calls: list[dict] = []

    async def update(self, *, upto_sequence, **kw):
        self.calls.append({"upto": upto_sequence, **kw})
        if self.result is None:
            return False
        self.text = self.result
        self.through = upto_sequence - 1
        return True

    def bind_answering(self, resolved):  # pragma: no cover - interface only
        pass


def _history(n=30, size=400, *, summary=None, older_max=None, first_sequence=1) -> LoadedHistory:
    items = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"{i:03d}".ljust(size, "x")}
        for i in range(n)
    ]
    history = LoadedHistory(items, [first_sequence + i for i in range(n)])
    history.chars_per_token = RATIO
    history.summary = summary
    history.older_max_sequence = older_max
    return history


async def _prepare(history, *, kind="persona_run", window=100_000, force=False, suffix=()):
    fit = HistoryFit(history, kind=kind, suffix=tuple(suffix))
    return await fit.prepare(
        _model(window), agent_chars=0, input="the question", force=force, usage_out=None
    )


def _text(message) -> str:
    return "".join(p.content for p in message.parts if isinstance(p, UserPromptPart))


@pytest.mark.asyncio
async def test_nothing_is_summarised_when_everything_fits():
    handle = FakeSummary()
    messages, info = await _prepare(_history(summary=handle))
    assert handle.calls == []
    assert len(messages) == 30
    assert info["messages_sent"] == 30 and info["trimmed"] is False
    assert info["summarised"] is False


@pytest.mark.asyncio
async def test_messages_left_out_are_summarised_up_to_the_first_one_kept():
    handle = FakeSummary()
    # A window of 2,000 tokens at 4 chars/token: roughly a dozen 400-char messages fit.
    messages, info = await _prepare(_history(summary=handle), window=2_000)
    (call,) = handle.calls
    kept = info["messages_sent"]
    assert 0 < kept < 30
    # sequences are 1..30: the first kept message has sequence 31 - kept
    assert call["upto"] == 31 - kept
    assert call["call"] == "persona_run" and call["reactive"] is False
    # The summary is the first message, framed as an automatic summary.
    assert isinstance(messages[0], ModelRequest)
    assert _text(messages[0]) == summary_block("NEW SUMMARY")
    assert "automatic summary" in _text(messages[0])
    assert info["summarised"] is True and info["summary_through_sequence"] == 30 - kept


@pytest.mark.asyncio
async def test_the_summary_counts_in_the_fit_so_it_never_squeezes_out_recent_messages_unseen():
    without = FakeSummary()
    _, info_without = await _prepare(_history(summary=without), window=2_000)
    big = FakeSummary(result="S" * 2_000)  # ~500 tokens
    messages, info_big = await _prepare(_history(summary=big), window=2_000)
    # More room spent on the summary leaves room for fewer messages - counted, not ignored.
    assert info_big["messages_sent"] < info_without["messages_sent"]
    assert info_big["summary_tokens"] == 500
    assert _text(messages[0]) == summary_block("S" * 2_000)


@pytest.mark.asyncio
async def test_messages_the_summary_covers_are_not_sent_again():
    handle = FakeSummary(text="old summary", through=20)
    messages, info = await _prepare(_history(summary=handle))
    # Sequences 1..30; 21..30 are not covered: the summary plus ten messages.
    assert len(messages) == 1 + 10
    assert _text(messages[0]) == summary_block("old summary")
    assert handle.calls == []
    assert info["messages_sent"] == 10


@pytest.mark.asyncio
async def test_messages_the_cost_cap_left_out_are_summarised_too():
    handle = FakeSummary()
    history = _history(n=5, summary=handle, older_max=40, first_sequence=41)
    _, _ = await _prepare(history)
    (call,) = handle.calls
    assert call["upto"] == 41  # everything before the first message of the candidate


@pytest.mark.asyncio
async def test_older_messages_already_covered_by_the_summary_ask_for_no_update():
    handle = FakeSummary(text="s", through=40)
    history = _history(n=5, summary=handle, older_max=40, first_sequence=41)
    await _prepare(history)
    assert handle.calls == []


@pytest.mark.asyncio
async def test_a_failed_update_goes_out_as_before_summaries_sends_it():
    handle = FakeSummary(result=None)
    messages, info = await _prepare(_history(summary=handle), window=2_000)
    assert len(handle.calls) == 1
    assert info["summarised"] is False
    assert info["trimmed"] is True
    assert info["messages_sent"] == len(messages)  # no summary block: messages only
    assert all(not _text(m).startswith("Summary of the earlier") for m in messages)


@pytest.mark.asyncio
async def test_a_failed_update_still_sends_an_older_summary_that_exists():
    handle = FakeSummary(text="older", through=3, result=None)
    messages, _ = await _prepare(_history(summary=handle), window=2_000)
    assert _text(messages[0]) == summary_block("older")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["guard", "something_else"])
async def test_the_guard_never_sees_the_summary_nor_triggers_one(kind):
    handle = FakeSummary(text="a summary", through=10)
    history = _history(summary=handle)
    messages, info = await _prepare(history, kind=kind, window=2_000)
    assert handle.calls == []
    assert "summarised" not in info
    assert all("Summary of the earlier" not in _text(m) for m in messages if hasattr(m, "parts"))
    # ... and its candidate is the plain one: nothing cut to the summary's cursor.
    plain, plain_info = HistoryFit(list(history), kind=kind).apply(
        _model(2_000), agent_chars=0, input="the question"
    )
    assert info["messages_sent"] == plain_info["messages_sent"]


def _contents(messages) -> list[str]:
    return [_text(m) if isinstance(m, ModelRequest) else m.parts[0].content for m in messages]


@pytest.mark.asyncio
async def test_routing_gets_the_stored_summary_then_the_last_six_messages_read_only():
    """Routing gets the stored summary, then the last six messages, read-only."""
    handle = FakeSummary(text="a summary", through=10)
    messages, info = await _prepare(_history(n=30, summary=handle), kind="routing")
    got = _contents(messages)
    assert got[0] == summary_block("a summary")
    assert [c[:3] for c in got[1:]] == [f"{i:03d}" for i in range(24, 30)]
    assert handle.calls == []  # never an update / fold
    assert (handle.text, handle.through) == ("a summary", 10)  # cursor untouched
    assert info["scope"] == "routing_tail"
    assert info["messages_sent"] == 6 and info["messages_available"] == 30
    assert info["summary_tokens"] > 0 and info["summarised"] is False
    assert info["trimmed"] is False


@pytest.mark.asyncio
async def test_routing_with_no_summary_yet_gets_only_the_last_six():
    handle = FakeSummary()
    messages, info = await _prepare(_history(n=30, summary=handle), kind="routing")
    assert [c[:3] for c in _contents(messages)] == [f"{i:03d}" for i in range(24, 30)]
    assert handle.calls == [] and info["summary_tokens"] == 0


@pytest.mark.asyncio
async def test_routing_with_fewer_than_six_messages_gets_all_of_them():
    messages, info = await _prepare(_history(n=4), kind="routing")
    assert len(messages) == 4 and info["messages_sent"] == 4


@pytest.mark.asyncio
async def test_routing_with_the_summary_switched_off_gets_the_tail_without_it():
    handle = FakeSummary(text="a summary", through=10, enabled=False)
    messages, _ = await _prepare(_history(n=30, summary=handle), kind="routing")
    assert len(messages) == 6 and "summary" not in _contents(messages)[0]


@pytest.mark.asyncio
async def test_routing_is_still_fitted_to_a_small_window_with_the_summary_counting():
    window = 450
    handle = FakeSummary(text="s" * 400, through=10)
    messages, info = await _prepare(_history(n=30, summary=handle), kind="routing", window=window)
    _, bare = await _prepare(_history(n=30, summary=FakeSummary()), kind="routing", window=window)
    assert _contents(messages)[0].startswith(summary_block("s"))
    # The summary takes room: fewer messages, and less room left, than with none.
    assert (info["messages_sent"], info["room_tokens"]) == (2, 200)
    assert (bare["messages_sent"], bare["room_tokens"]) == (3, 347)
    assert info["trimmed"] is True
    assert handle.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", SUMMARY_CALL_KINDS)
async def test_the_answering_calls_all_carry_the_summary(kind):
    handle = FakeSummary(text="a summary", through=10)
    messages, _ = await _prepare(_history(summary=handle), kind=kind)
    assert _text(messages[0]) == summary_block("a summary")


@pytest.mark.asyncio
async def test_the_switch_off_means_the_history_as_before_exactly():
    handle = FakeSummary(text="a summary", through=10, enabled=False)
    history = _history(summary=handle)
    messages, info = await _prepare(history, window=2_000)
    plain, plain_info = HistoryFit(history, kind="persona_run").apply(
        _model(2_000), agent_chars=0, input="the question"
    )
    assert handle.calls == []
    assert info == plain_info
    assert len(messages) == len(plain)


@pytest.mark.asyncio
async def test_a_plain_list_candidate_is_the_history_as_before_exactly():
    messages, info = await _prepare([{"role": "user", "content": "hi"}], window=2_000)
    assert len(messages) == 1 and "summarised" not in info


@pytest.mark.asyncio
async def test_a_reactive_update_summarises_the_older_half_of_what_was_sent():
    handle = FakeSummary()
    messages, info = await _prepare(_history(n=10, summary=handle), force=True)
    (call,) = handle.calls
    assert call["reactive"] is True
    assert call["upto"] == 6  # sequences 1..10: the older half (1..5) is folded
    assert info["messages_sent"] == 5 and info["summarised"] is True
    assert _text(messages[0]) == summary_block("NEW SUMMARY")


@pytest.mark.asyncio
async def test_a_reactive_update_with_one_message_left_changes_nothing():
    handle = FakeSummary()
    _, info = await _prepare(_history(n=1, summary=handle), force=True)
    assert handle.calls == []
    assert info["summarised"] is False


@pytest.mark.asyncio
async def test_the_suffix_still_follows_the_history():
    handle = FakeSummary(text="s", through=3)
    suffix = (ModelRequest(parts=[UserPromptPart(content="replayed")]),)
    messages, _ = await _prepare(_history(n=4, summary=handle), suffix=suffix)
    assert _text(messages[-1]) == "replayed"
