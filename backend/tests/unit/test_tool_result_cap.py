"""The limit a model's settings resolve to, and how a result is
cut to it (text start + end, structured field by field), and the memory
behind ``read_more``."""

from __future__ import annotations

import json
import re

import pytest

from backend.agents.tool_result_cap import (
    ReadMoreError,
    ToolResultCap,
    result_text,
    shorten_structured,
    shorten_text,
    tool_result_limit_of,
)
from backend.constants import (
    READ_MORE_MAX_STORED_RESULTS,
    TOOL_RESULT_AUTO_MAX_CHARS,
    TOOL_RESULT_AUTO_MIN_CHARS,
    TOOL_RESULT_AUTO_NO_WINDOW_CHARS,
)
from backend.providers.labels import ModelLabel, tag_model
from backend.providers.tool_result_limit import (
    automatic_tool_result_limit,
    context_window_chars,
    resolve_tool_result_limit,
)

# --- the limit ----------


def test_automatic_is_five_percent_of_the_window_in_characters():
    # 100k tokens -> 5k tokens -> 20k characters at 4 characters per token.
    assert automatic_tool_result_limit(100_000) == 20_000
    assert automatic_tool_result_limit(200_000) == 40_000


@pytest.mark.parametrize(
    ("window", "expected"),
    [
        (1_000, TOOL_RESULT_AUTO_MIN_CHARS),
        (20_479, TOOL_RESULT_AUTO_MIN_CHARS),
        (1_000_000, TOOL_RESULT_AUTO_MAX_CHARS),
        (2_000_000, TOOL_RESULT_AUTO_MAX_CHARS),
    ],
)
def test_automatic_is_clamped_to_four_to_sixty_four_kb(window, expected):
    assert automatic_tool_result_limit(window) == expected


@pytest.mark.parametrize("window", [None, 0, -1])
def test_a_missing_window_is_sixteen_kb(window):
    assert automatic_tool_result_limit(window) == TOOL_RESULT_AUTO_NO_WINDOW_CHARS == 16 * 1024


def test_an_override_wins_over_the_window():
    assert resolve_tool_result_limit(200_000, 5_000) == 5_000
    assert resolve_tool_result_limit(None, 5_000) == 5_000
    assert resolve_tool_result_limit(200_000, None) == 40_000
    assert context_window_chars(2_000) == 8_000


def test_the_running_models_tag_gives_its_limit_and_an_untagged_model_the_default():
    class M:
        model_name = "m"

    tagged, untagged = M(), M()
    tag_model(tagged, ModelLabel("m", "m", None, tool_result_chars=7_000))
    assert tool_result_limit_of(tagged) == 7_000
    assert tool_result_limit_of(untagged) == TOOL_RESULT_AUTO_NO_WINDOW_CHARS


# --- text ----------


def test_text_within_the_limit_is_returned_unchanged():
    assert shorten_text("abc", 3, "c1") == "abc"


def test_text_keeps_two_thirds_start_one_third_end_and_a_marker():
    text = "".join(chr(ord("a") + i % 26) for i in range(100_000))
    out = shorten_text(text, 3_000, "c7")
    assert len(out) <= 3_000
    found = re.search(r"…\[[\d.]+ KB cut — call read_more with call=c7 to see the rest\]…", out)
    assert found is not None
    marker = found.group(0)
    head, tail = out.split(marker)
    assert text.startswith(head) and text.endswith(tail)
    cut = len(text) - len(head) - len(tail)
    assert f"{cut / 1024:.1f} KB" in marker
    assert len(head) > 1.9 * len(tail) and len(head) < 2.1 * len(tail)
    assert len(head) + len(tail) + len(marker) == len(out)


def test_cutting_is_deterministic():
    text = "x" * 50_000
    assert shorten_text(text, 4_000, "c1") == shorten_text(text, 4_000, "c1")


def test_unicode_is_cut_on_characters_never_inside_one():
    text = "héllo wörld — 日本語 " * 5_000
    out = shorten_text(text, 2_000, "c1")
    assert len(out) <= 2_000
    out.encode("utf-8")  # no lone surrogates
    assert out.startswith("héllo wörld") and out.endswith("日本語 ")


@pytest.mark.parametrize("cap", [0, 1, 10, 40])
def test_a_limit_smaller_than_the_marker_leaves_the_marker_alone(cap):
    out = shorten_text("z" * 10_000, cap, "c1")
    assert out.startswith("…[") and out.endswith("]…") and "zzz" not in out


# --- structured ----------


def _size(value) -> int:
    return len(result_text(value))


def test_structured_within_the_limit_is_returned_as_is_and_with_the_same_object_shape():
    value = {"a": 1, "b": ["x"]}
    assert shorten_structured(value, 1_000, "c1") == value


def test_long_strings_are_shortened_field_by_field_and_other_fields_survive():
    value = {"exit_code": 0, "stdout": "o" * 500_000, "stderr": "e" * 100, "timed_out": False}
    out = shorten_structured(value, 8_000, "c2")
    assert _size(out) <= 8_000
    assert (out["exit_code"], out["stderr"], out["timed_out"]) == (0, "e" * 100, False)
    assert "KB cut — call read_more with call=c2" in out["stdout"]
    assert out["stdout"].startswith("o" * 100) and out["stdout"].endswith("o" * 100)
    json.loads(result_text(out))


def test_long_lists_keep_their_first_items_and_end_with_a_count():
    value = {"rows": [{"id": i, "v": "x" * 30} for i in range(5_000)]}
    out = shorten_structured(value, 6_000, "c3")
    assert _size(out) <= 6_000
    rows = out["rows"]
    assert rows[0] == {"id": 0, "v": "x" * 30} and rows[1]["id"] == 1
    assert rows[-1].startswith("… ") and "more items (call read_more with call=c3)" in rows[-1]
    shown = len(rows) - 1
    assert f"… {5_000 - shown} more items" in rows[-1]
    json.loads(result_text(out))


def test_long_dicts_keep_their_first_keys_and_end_with_a_count():
    value = {f"k{i:05d}": i for i in range(20_000)}
    out = shorten_structured(value, 3_000, "c1")
    assert _size(out) <= 3_000
    assert list(out)[0] == "k00000" and list(out)[-1] == "…"
    assert "more fields" in out["…"]


def test_nested_structures_stay_valid_and_within_the_limit():
    value = {"a": [{"b": ["s" * 20_000] * 50, "c": {"d": "t" * 50_000}}] * 50}
    out = shorten_structured(value, 5_000, "c1")
    assert _size(out) <= 5_000
    assert json.loads(result_text(out)) == out


@pytest.mark.parametrize("limit", [1_024, 2_000, 4_096])
def test_tiny_limits_still_fit_and_stay_valid(limit):
    value = {"items": [{"name": "n" * 100, "n": i} for i in range(1_000)], "text": "u" * 100_000}
    out = shorten_structured(value, limit, "c12")
    assert _size(out) <= limit
    assert json.loads(result_text(out)) == out


def test_a_structure_nothing_trims_into_the_limit_falls_back_to_cut_text():
    # Thousands of keys each holding a long key name cannot be trimmed small
    # enough by cutting values; the serialized form is cut as text instead.
    value = {("k" * 200) + str(i): 1 for i in range(2_000)}
    out = shorten_structured(value, 1_024, "c1")
    assert isinstance(out, (dict, str))
    assert _size(out) <= 1_024 or isinstance(out, str)
    if isinstance(out, str):
        assert len(out) <= 1_024 and "KB cut" in out


def test_non_json_values_are_measured_through_their_str():
    assert result_text({"when": object}).startswith('{"when":"<class')


# --- the memory behind read_more ----------


def test_apply_returns_a_fitting_value_unchanged_and_stores_nothing():
    cap = ToolResultCap()
    outcome = cap.apply({"a": 1}, 1_000)
    assert outcome.value == {"a": 1} and outcome.cut is None and not cap.has_cuts


def test_apply_numbers_the_cuts_and_reports_the_sizes():
    cap = ToolResultCap()
    first = cap.apply("a" * 10_000, 2_000)
    second = cap.apply({"k": "b" * 10_000}, 2_000)
    assert (first.cut.call_id, second.cut.call_id) == ("c1", "c2")
    assert first.cut.full_chars == 10_000 and first.cut.sent_chars == len(first.value) <= 2_000
    assert second.cut.sent_chars == _size(second.value) <= 2_000
    assert cap.has_cuts
    assert first.cut.payload() == {
        "call": "c1",
        "sent_chars": len(first.value),
        "full_chars": 10_000,
    }


def test_read_pages_cover_the_whole_text_in_order():
    cap = ToolResultCap()
    text = "".join(f"{i:05d}," for i in range(5_000))
    cap.apply(text, 2_000)
    start, parts = 0, []
    while True:
        page = cap.read("c1", start, None, 2_000)
        assert len(page) <= 2_000
        header, body, footer = (
            page.split("\n")[0],
            page.split("\n", 1)[1].rsplit("\n", 1)[0],
            page.rsplit("\n", 1)[1],
        )
        end = int(header.split("-")[1].split(" ")[0])
        parts.append(body)
        if footer == "End of the result.":
            break
        assert footer == f"Next: call read_more with call=c1, from={end}."
        start = end
    assert "".join(parts) == text


def test_read_honours_length_but_never_exceeds_the_limit():
    cap = ToolResultCap()
    cap.apply("a" * 10_000, 1_024)
    small = cap.read("c1", 100, 50, 1_024)
    assert small.split("\n")[1] == "a" * 50
    assert len(cap.read("c1", 0, 9_999, 1_024)) <= 1_024


def test_read_refuses_an_unknown_call_a_negative_start_and_one_past_the_end():
    cap = ToolResultCap()
    cap.apply("a" * 5_000, 1_024)
    with pytest.raises(ReadMoreError, match="no cut result 'c2'.*Results that were cut: c1"):
        cap.read("c2", 0, None, 1_024)
    with pytest.raises(ReadMoreError, match="from must be 0 or more"):
        cap.read("c1", -1, None, 1_024)
    with pytest.raises(ReadMoreError, match="past the end of call c1 \\(5000 chars\\)"):
        cap.read("c1", 5_000, None, 1_024)


def test_the_memory_is_bounded_oldest_first():
    cap = ToolResultCap()
    for _ in range(READ_MORE_MAX_STORED_RESULTS + 3):
        cap.apply("a" * 3_000, 1_024)
    assert cap.stored("c1") is None and cap.stored("c3") is None
    assert cap.stored("c4") is not None
    assert cap.stored(f"c{READ_MORE_MAX_STORED_RESULTS + 3}") is not None


def test_a_redacted_result_is_flagged_for_the_records():
    cap = ToolResultCap()
    cap.apply("a" * 3_000, 1_024, redacted=True)
    cap.apply("a" * 3_000, 1_024)
    assert cap.stored("c1").redacted is True and cap.stored("c2").redacted is False


@pytest.mark.parametrize(
    "value",
    [
        list(range(200_000)),
        {f"k{i}": i for i in range(100_000)},
        ["x" * 20 for _ in range(100_000)],
    ],
    ids=["200k-ints", "100k-small-keys", "100k-20-char-strings"],
)
def test_a_structured_cut_carries_as_many_items_as_fit(value):
    limit = 4_096
    out = shorten_structured(value, limit, "c1")
    size = len(result_text(out))
    assert limit * 0.7 <= size <= limit
    json.loads(result_text(out))  # still valid JSON


def test_a_dropped_cut_id_is_named_as_no_longer_kept():
    from backend.agents.tool_result_cap import ReadMoreError, ToolResultCap
    from backend.constants import READ_MORE_MAX_STORED_RESULTS

    cap = ToolResultCap()
    for _ in range(READ_MORE_MAX_STORED_RESULTS + 1):
        cap.apply("x" * 5_000, 1_000)
    with pytest.raises(ReadMoreError) as dropped:
        cap.read("c1", 0, None, 1_000)
    assert str(dropped.value) == (
        f"c1 is no longer kept (only the last {READ_MORE_MAX_STORED_RESULTS} cut results are)."
    )
    with pytest.raises(ReadMoreError, match="There is no cut result 'c999'"):
        cap.read("c999", 0, None, 1_000)


def test_a_nested_consult_cap_prefixes_its_ids_and_reads_them_back():
    from backend.agents.tool_result_cap import ReadMoreError, ToolResultCap

    cap = ToolResultCap("k3.")
    out = cap.apply("y" * 5_000, 1_000)
    assert out.cut is not None and out.cut.call_id == "k3.c1"
    assert "call=k3.c1" in out.value
    assert cap.read("k3.c1", 0, 100, 1_000).startswith("[chars 0-")
    with pytest.raises(ReadMoreError, match="There is no cut result 'c1'"):
        cap.read("c1", 0, None, 1_000)


def test_the_tools_free_prompt_form_drops_the_read_more_hints():
    from backend.agents.tool_result_cap import (
        shorten_structured,
        shorten_text,
        without_read_more_hints,
    )

    text = without_read_more_hints(shorten_text("z" * 5_000, 1_000, "c2"))
    assert "KB cut]" in text and "read_more" not in text
    nested = without_read_more_hints(
        json.dumps(shorten_structured(list(range(5_000)), 1_000, "k1.c4"))
    )
    assert "more items" in nested and "read_more" not in nested


def test_last_substantive_call_skips_only_builtin_bookkeeping_tools():
    from backend.agents.groups.base import SubagentToolCall, last_substantive_call

    def call(tool, builtin):
        return SubagentToolCall(
            skill_name=None,
            mcp_server_name="s",
            mcp_tool=tool,
            arguments={},
            tool_result="r",
            builtin=builtin,
        )

    real = call("lookup", False)
    assert (
        last_substantive_call([real, call("read_more", True), call("suggest_next_prompt", True)])
        is real
    )
    # Another server's tool that happens to share the name is a real call.
    foreign = call("read_more", False)
    assert last_substantive_call([real, foreign]) is foreign


def test_last_substantive_call_counts_helper_built_ins_as_work():
    from backend.agents.groups.base import SubagentToolCall, last_substantive_call

    def call(tool, builtin):
        return SubagentToolCall(
            skill_name=None,
            mcp_server_name="s",
            mcp_tool=tool,
            arguments={},
            tool_result="r",
            builtin=builtin,
        )

    real = call("lookup", False)
    saved = call("save_helper", True)
    assert last_substantive_call([real, saved, call("read_more", True)]) is saved
    deleted = call("delete_helper", True)
    assert last_substantive_call([real, deleted, call("suggest_next_prompt", True)]) is deleted
