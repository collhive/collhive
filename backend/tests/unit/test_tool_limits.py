"""The turn's effective tool-call limits and its budget state.

``effective_tool_call_limits`` is the ONE function that decides which limits
a turn runs under (the lowest hard and the lowest SET soft across the
conversation's selected personas); ``ToolCallBudget`` carries them through a
turn with the once-per-answer soft-limit question. Pure — no database.
"""

from __future__ import annotations

import pytest

from backend.agents.tool_limits import (
    ToolCallBudget,
    ToolCallLimits,
    effective_tool_call_limits,
)
from backend.constants import DEFAULT_TOOL_CALL_HARD_LIMIT

# ---------------------------------------------------------------------------
# effective_tool_call_limits
# ---------------------------------------------------------------------------


def test_one_persona_runs_under_its_own_limits():
    assert effective_tool_call_limits([ToolCallLimits(hard=8, soft=3)]) == ToolCallLimits(8, 3)
    assert effective_tool_call_limits([ToolCallLimits(hard=10)]) == ToolCallLimits(10, None)


def test_several_personas_take_the_lowest_hard_and_the_lowest_set_soft():
    """Soft 4 / hard 10 and soft — / hard 8 give
    soft 4, hard 8 — the lowest of EACH, from different personas."""
    limits = [ToolCallLimits(hard=10, soft=4), ToolCallLimits(hard=8, soft=None)]
    assert effective_tool_call_limits(limits) == ToolCallLimits(hard=8, soft=4)


def test_lowest_wins_whatever_the_order():
    """The first persona's limits never win by position (the mutation this
    pins: lowest-wins replaced by first-persona)."""
    first_is_highest = [
        ToolCallLimits(hard=20, soft=9),
        ToolCallLimits(hard=12, soft=6),
        ToolCallLimits(hard=15, soft=None),
    ]
    assert effective_tool_call_limits(first_is_highest) == ToolCallLimits(hard=12, soft=6)
    assert effective_tool_call_limits(reversed(first_is_highest)) == ToolCallLimits(12, 6)


def test_unset_soft_limits_are_ignored_not_read_as_zero():
    assert effective_tool_call_limits(
        [ToolCallLimits(hard=10), ToolCallLimits(hard=10, soft=7), ToolCallLimits(hard=10)]
    ) == ToolCallLimits(hard=10, soft=7)


def test_no_persona_sets_a_soft_limit():
    assert effective_tool_call_limits(
        [ToolCallLimits(hard=10), ToolCallLimits(hard=6)]
    ) == ToolCallLimits(hard=6, soft=None)


def test_a_soft_limit_at_or_above_the_effective_hard_limit_is_dropped():
    """soft 9 / hard 10 and soft — / hard 5: the hard limit (5) stops the
    loop before the soft one (9) could ever ask, so there is no soft limit."""
    assert effective_tool_call_limits(
        [ToolCallLimits(hard=10, soft=9), ToolCallLimits(hard=5)]
    ) == ToolCallLimits(hard=5, soft=None)
    assert effective_tool_call_limits(
        [ToolCallLimits(hard=10, soft=5), ToolCallLimits(hard=5)]
    ) == ToolCallLimits(hard=5, soft=None)


def test_a_persona_with_the_hard_limit_off_contributes_no_limit():
    """The lowest hard limit among the personas that SET one; an
    off persona (``hard=None``) never lowers or raises it."""
    assert effective_tool_call_limits(
        [ToolCallLimits(hard=None), ToolCallLimits(hard=8)]
    ) == ToolCallLimits(hard=8, soft=None)
    assert effective_tool_call_limits(
        [ToolCallLimits(hard=8), ToolCallLimits(hard=None), ToolCallLimits(hard=5)]
    ) == ToolCallLimits(hard=5, soft=None)


def test_all_personas_off_is_unlimited():
    assert effective_tool_call_limits(
        [ToolCallLimits(hard=None), ToolCallLimits(hard=None)]
    ) == ToolCallLimits(hard=None, soft=None)
    assert effective_tool_call_limits([ToolCallLimits(hard=None)]).hard is None


def test_with_no_effective_hard_limit_a_soft_limit_stays():
    """soft 100 with every hard limit off: nothing to be at or above, so the
    employee is still asked; the lowest soft among the personas wins."""
    assert effective_tool_call_limits(
        [ToolCallLimits(hard=None, soft=100), ToolCallLimits(hard=None, soft=7)]
    ) == ToolCallLimits(hard=None, soft=7)
    assert effective_tool_call_limits([ToolCallLimits(hard=None, soft=3)]) == ToolCallLimits(
        hard=None, soft=3
    )


def test_an_off_persona_does_not_save_a_soft_limit_from_the_effective_hard_one():
    """Persona A: hard off / soft 9; persona B: hard 5. Effective hard 5 (B's),
    so A's soft 9 is at/above it and dropped, as without the off persona."""
    assert effective_tool_call_limits(
        [ToolCallLimits(hard=None, soft=9), ToolCallLimits(hard=5)]
    ) == ToolCallLimits(hard=5, soft=None)
    # ...and a soft below B's hard survives.
    assert effective_tool_call_limits(
        [ToolCallLimits(hard=None, soft=3), ToolCallLimits(hard=5)]
    ) == ToolCallLimits(hard=5, soft=3)


def test_no_persona_is_the_default_hard_limit():
    assert effective_tool_call_limits([]) == ToolCallLimits(DEFAULT_TOOL_CALL_HARD_LIMIT, None)


# ---------------------------------------------------------------------------
# ToolCallBudget
# ---------------------------------------------------------------------------


def _asker(answer: bool | None, calls: list[tuple[int, int, int | None]]):
    async def ask(calls_made: int, soft: int, hard: int | None) -> bool | None:
        calls.append((calls_made, soft, hard))
        return answer

    return ask


def test_without_an_ask_the_soft_limit_is_ignored():
    """An automation step (nobody to ask): only the hard limit applies."""
    budget = ToolCallBudget(ToolCallLimits(hard=4, soft=2))
    assert budget.soft is None
    assert not any(budget.should_ask(n) for n in range(10))


def test_hard_only_none_is_unlimited():
    budget = ToolCallBudget.hard_only(None)
    assert (budget.hard, budget.soft) == (None, None)


@pytest.mark.asyncio
async def test_the_question_passes_no_hard_limit_when_there_is_none():
    calls: list[tuple[int, int, int | None]] = []
    budget = ToolCallBudget(ToolCallLimits(hard=None, soft=3), ask=_asker(True, calls))
    assert budget.should_ask(3)
    assert await budget.ask_employee(3) == "continue"
    assert calls == [(3, 3, None)]
    assert not budget.should_ask(4)


def test_hard_only_has_no_soft_limit():
    budget = ToolCallBudget.hard_only(7)
    assert (budget.hard, budget.soft, budget.ask) == (7, None, None)


@pytest.mark.asyncio
async def test_the_question_is_asked_once_per_answer():
    calls: list[tuple[int, int, int]] = []
    budget = ToolCallBudget(ToolCallLimits(hard=6, soft=2), ask=_asker(True, calls))
    assert [budget.should_ask(n) for n in range(3)] == [False, False, True]
    assert await budget.ask_employee(2) == "continue"
    assert calls == [(2, 2, 6)]
    assert budget.stopped is None
    # Continue: never asked again in this answer.
    assert not any(budget.should_ask(n) for n in range(3, 6))


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "outcome"), [(False, "stop"), (None, "timeout")])
async def test_stop_and_no_answer_stop_the_answer(answer, outcome):
    budget = ToolCallBudget(ToolCallLimits(hard=6, soft=2), ask=_asker(answer, []))
    assert await budget.ask_employee(2) == outcome
    assert budget.stopped == outcome


@pytest.mark.asyncio
async def test_a_prompt_that_fails_counts_as_no_answer():
    async def broken(*_args):
        raise RuntimeError("socket closed")

    budget = ToolCallBudget(ToolCallLimits(hard=6, soft=2), ask=broken)
    assert await budget.ask_employee(2) == "timeout"
    assert budget.stopped == "timeout"
    assert budget.asked is True


# ---------------------------------------------------------------------------
# "Unlimited" as the engine sees it
# ---------------------------------------------------------------------------


def test_no_hard_limit_means_no_request_limit_either():
    """pydantic-ai's ``UsageLimits.request_limit`` defaults to 50, so an
    unlimited loop must say ``None`` explicitly; a set hard limit still
    derives it (the request_limit trap, ARCHITECTURE.md)."""
    from backend.agents.groups.base import _tool_loop_request_limit, _tool_max_retries
    from backend.constants import TOOL_LOOP_REQUEST_HEADROOM

    assert _tool_loop_request_limit(None) is None
    assert _tool_loop_request_limit(7) == 7 + 1 + TOOL_LOOP_REQUEST_HEADROOM
    # The engine's per-tool ceiling sits one above the failure limit, whatever
    # the hard limit: it can never fire before our own count.
    assert _tool_max_retries(ToolCallBudget.hard_only(None)) == 10 + 1
    assert _tool_max_retries(ToolCallBudget.hard_only(7, failure_limit=3)) == 3 + 1


def test_the_failure_limit_is_the_lowest_across_personas_and_defaults_to_ten():
    from backend.agents.tool_limits import effective_tool_call_limits

    assert ToolCallLimits(hard=None).failure_limit == 10
    effective = effective_tool_call_limits(
        [
            ToolCallLimits(hard=None, failure_limit=7),
            ToolCallLimits(hard=5, failure_limit=3),
            ToolCallLimits(hard=None, failure_limit=9),
        ]
    )
    assert (effective.hard, effective.failure_limit) == (5, 3)


def test_the_budget_counts_failures_in_a_row_and_a_success_resets_it():
    budget = ToolCallBudget.hard_only(None, failure_limit=3)
    assert [budget.record_failure(), budget.record_failure()] == [False, False]
    budget.record_success()
    assert budget.failures_in_a_row == 0
    assert [budget.record_failure(), budget.record_failure(), budget.record_failure()] == [
        False,
        False,
        True,
    ]
