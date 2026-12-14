"""History sized by tokens: the one trimming function, the token
estimate's calibration from a previous prompt's measured usage, and the reserve
a model keeps for its answer. Hermetic: no database, no network."""

from __future__ import annotations

import pytest

from backend.agents._history import (
    estimate_tokens,
    fit_history,
    ratio_from_calls,
    reserve_for,
)
from backend.constants import ANSWER_RESERVE_TOKENS, CHARS_PER_TOKEN
from backend.providers.labels import ModelLabel


def _msgs(n: int, size: int = 400) -> list[dict]:
    """*n* messages of *size* characters (100 tokens each at 4 chars/token),
    oldest first, each content starting with its index."""
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"{i:03d}".ljust(size, "x")}
        for i in range(n)
    ]


def _fit(candidate, *, fixed=0, window=None, reserve=0, ratio=4.0):
    return fit_history(candidate, fixed_chars=fixed, window=window, reserve=reserve, ratio=ratio)


def test_estimate_tokens_is_chars_over_ratio_rounded_up():
    assert estimate_tokens(400, 4.0) == 100
    assert estimate_tokens(401, 4.0) == 101
    assert estimate_tokens(0, 4.0) == 0


def test_no_window_recorded_means_the_candidate_is_untouched():
    cand = _msgs(30)
    assert _fit(cand, fixed=10**9, window=None) == cand


def test_a_large_window_does_not_trim():
    cand = _msgs(30)  # 3000 tokens
    assert _fit(cand, fixed=4000, window=200_000, reserve=4096) == cand


def test_a_small_window_trims_oldest_first():
    cand = _msgs(30)  # 100 tokens each
    # room = 1000 - 0 - 0 -> the 10 newest
    out = _fit(cand, window=1000)
    assert out == cand[-10:]


def test_the_fixed_part_and_the_reserve_come_off_the_window():
    cand = _msgs(30)
    # fixed 800 chars = 200 tokens, reserve 300: room = 1000 - 200 - 300 = 500 -> 5 messages
    assert _fit(cand, fixed=800, window=1000, reserve=300) == cand[-5:]


def test_a_bigger_fixed_part_leaves_less_history():
    cand = _msgs(30)
    routing = _fit(cand, fixed=400, window=2000, reserve=500)
    heavy = _fit(cand, fixed=4000, window=2000, reserve=500)
    assert len(routing) > len(heavy)


def test_the_newest_message_is_kept_even_when_alone_it_exceeds_the_room():
    cand = _msgs(5, size=4000)  # 1000 tokens each
    out = _fit(cand, window=500)
    assert out == [cand[-1]]


def test_nothing_fits_when_the_fixed_part_alone_fills_the_window_but_the_newest_stays():
    cand = _msgs(5)
    out = _fit(cand, fixed=10_000, window=1000, reserve=100)
    assert out == [cand[-1]]


def test_the_ratio_scales_the_estimate():
    cand = _msgs(30)
    four = _fit(cand, window=1000, ratio=4.0)
    two = _fit(cand, window=1000, ratio=2.0)  # 200 tokens each
    assert len(two) < len(four)


def test_an_empty_candidate_stays_empty():
    assert _fit([], window=10) == []


def test_the_window_is_the_only_bound_the_walk_stops_at_the_first_message_that_does_not_fit():
    # A short old message after a long one must not sneak back in.
    cand = [
        {"role": "user", "content": "a" * 40},
        {"role": "assistant", "content": "b" * 4000},
        {"role": "user", "content": "c" * 40},
    ]
    out = _fit(cand, window=100)
    assert out == [cand[2]]


# -- calibration -------------------------------------------------------------


def _call(chars, tokens, **extra):
    return {
        "agent_purpose": "x",
        "input_tokens": tokens,
        "requests": 1,
        "input_chars": chars,
        **extra,
    }


def test_a_measurement_equal_to_the_default_is_still_flagged_measured():
    assert ratio_from_calls([_call(4000, 1000)]) == (4.0, True)


def test_a_measured_ratio_is_used():
    assert ratio_from_calls([_call(3000, 1000)]) == (pytest.approx(3.0), True)


def test_the_ratio_sums_over_the_calls_that_have_both():
    calls = [_call(3000, 1000), _call(5000, 1000)]
    assert ratio_from_calls(calls) == (pytest.approx(4.0), True)


@pytest.mark.parametrize(
    "calls",
    [
        None,
        [],
        [{"agent_purpose": "x", "input_tokens": 100, "requests": 1}],  # pre-change row
        [_call(300, 0)],  # zero tokens
        [_call(0, 100)],  # zero ratio
        [_call(300, 100, carried_attachments=True)],  # a call that carried attachments
        [{**_call(300, 100), "requests": 3}],  # a tool loop: chars of one request, tokens of three
        [_call(100_000, 10)],  # absurd: 10000 chars per token
        [_call(10, 100)],  # absurd: 0.1 chars per token
        [{"input_chars": "lots", "input_tokens": 10, "requests": 1}],
    ],
)
def test_anything_unusable_falls_back_to_the_constant(calls):
    assert ratio_from_calls(calls) == (CHARS_PER_TOKEN, False)


def test_a_call_that_carried_attachments_is_left_out_not_the_whole_row():
    calls = [_call(9000, 100, carried_attachments=True), _call(3000, 1000)]
    assert ratio_from_calls(calls) == (pytest.approx(3.0), True)


# -- the reserve -------------------------------------------------------------


def test_the_reserve_is_the_models_max_output_when_set_else_the_constant():
    assert reserve_for(ModelLabel("a", "a", max_output_tokens=1234)) == 1234
    assert reserve_for(ModelLabel("a", "a")) == ANSWER_RESERVE_TOKENS
    assert reserve_for(ModelLabel("a", "a", max_output_tokens=0)) == ANSWER_RESERVE_TOKENS
