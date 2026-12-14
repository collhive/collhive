"""The one freshness rule (`turn_may_be_running`) that both
the ↻ Retry decision and the conversation read's `running` use, at its
boundaries."""

from datetime import timedelta

import pytest

from backend.constants import CHAT_TURN_HEARTBEAT_STALE_SECONDS, CHAT_TURN_MAX_RUNNING_SECONDS
from backend.services._conversations_persistence import turn_may_be_running

_STALE = timedelta(seconds=CHAT_TURN_HEARTBEAT_STALE_SECONDS)
_MAX = timedelta(seconds=CHAT_TURN_MAX_RUNNING_SECONDS)
_TICK = timedelta(milliseconds=1)


@pytest.mark.parametrize(
    ("heartbeat_age", "prompt_age", "running"),
    [
        # A heartbeat decides, whatever the prompt's age.
        (timedelta(seconds=0), timedelta(seconds=1), True),
        (_STALE - _TICK, _MAX * 10, True),  # the stale-heartbeat bug: past 30 min, still alive
        (_STALE, timedelta(seconds=200), False),
        (_STALE + _TICK, timedelta(seconds=200), False),
        # No heartbeat (a prompt stored): the 30-minute rule.
        (None, timedelta(seconds=5), True),
        (None, _MAX, True),
        (None, _MAX + _TICK, False),
    ],
)
def test_turn_may_be_running(heartbeat_age, prompt_age, running):
    assert turn_may_be_running(heartbeat_age, prompt_age, ended=False, has_outcome=False) is running


def test_an_ended_attempt_is_not_running_however_fresh_its_beat():
    assert (
        turn_may_be_running(
            timedelta(seconds=1), timedelta(seconds=1), ended=True, has_outcome=False
        )
        is False
    )


@pytest.mark.parametrize("has_outcome", [False, True])
def test_a_recorded_outcome_never_ends_a_live_attempt(has_outcome):
    """A fire-and-forget audit row may land after a
    ↻ Retry's claim — liveness never reads outcomes for a heartbeat."""
    assert (
        turn_may_be_running(
            timedelta(seconds=1), timedelta(seconds=1), ended=False, has_outcome=has_outcome
        )
        is True
    )


def test_a_prompt_with_no_heartbeat_and_an_outcome_is_finished():
    """The old rule: anything recorded means it ended."""
    assert turn_may_be_running(None, timedelta(seconds=5), ended=False, has_outcome=True) is False


def test_the_staleness_is_a_multiple_of_the_interval():
    """A beat or two lost to a slow database never reads as a crash."""
    from backend.constants import CHAT_TURN_HEARTBEAT_INTERVAL_SECONDS

    assert CHAT_TURN_HEARTBEAT_STALE_SECONDS >= 3 * CHAT_TURN_HEARTBEAT_INTERVAL_SECONDS
