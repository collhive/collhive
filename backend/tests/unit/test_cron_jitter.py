"""Random spread of a cron schedule (decisions 2026-11-24): the pure
helpers in ``backend.schemas.cron_schedule`` and the scheduler's
``_compute_next_run_at`` (rolled once, RNG passed in, anchored to the occurrence)."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from backend.automations.graph_runner import (
    TRIGGER_SCHEDULE_KEYS,
    normalize_trigger_schedule_override,
)
from backend.automations.graph_validation import scheduled_trigger_params_problem
from backend.automations.scheduler import _compute_next_run_at
from backend.schemas.automations import AutomationSchedule
from backend.schemas.cron_schedule import (
    CronScheduleError,
    describe_cron,
    max_jitter_seconds,
    preview_cron_schedule,
    scheduled_step_summary,
    validate_jitter,
)

BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 11, 24, 6, 0, tzinfo=UTC)  # 07:00 in Berlin, before today's 09:00
DAILY = {"cron": "0 9 * * *", "timezone": "Europe/Berlin", "jitter_seconds": 7200}


class _FixedRng(random.Random):
    """A generator that returns a chosen offset (clamped into the asked range)."""

    def __init__(self, offset: int) -> None:
        super().__init__(0)
        self.offset = offset

    def randint(self, a: int, b: int) -> int:  # type: ignore[override]
        return min(max(self.offset, a), b)


# --- 1. the offset is always inside [occurrence, occurrence + jitter] --------


def test_offset_never_outside_the_window():
    occurrence = datetime(2026, 11, 24, 8, 0, tzinfo=UTC)  # 09:00 Berlin
    rng = random.Random(1155)
    for _ in range(2000):
        run = _compute_next_run_at(DAILY, {}, NOW, rng)
        assert run is not None
        assert occurrence <= run <= occurrence + timedelta(seconds=7200)


def test_the_window_edges_are_reachable():
    occurrence = datetime(2026, 11, 24, 8, 0, tzinfo=UTC)
    assert _compute_next_run_at(DAILY, {}, NOW, _FixedRng(0)) == occurrence
    assert _compute_next_run_at(DAILY, {}, NOW, _FixedRng(10**9)) == occurrence + timedelta(
        seconds=7200
    )


def test_a_seeded_rng_gives_a_deterministic_pick_in_whole_seconds():
    first = _compute_next_run_at(DAILY, {}, NOW, random.Random(7))
    second = _compute_next_run_at(DAILY, {}, NOW, random.Random(7))
    assert first == second
    assert first is not None and first.microsecond == 0
    other = {_compute_next_run_at(DAILY, {}, NOW, random.Random(s)) for s in range(20)}
    assert len(other) > 10


def test_no_jitter_is_the_plain_occurrence():
    plain = {"cron": "0 9 * * *", "timezone": "Europe/Berlin"}
    assert _compute_next_run_at(plain, {}, NOW) == datetime(2026, 11, 24, 8, 0, tzinfo=UTC)
    assert _compute_next_run_at(plain | {"jitter_seconds": None}, {}, NOW) == datetime(
        2026, 11, 24, 8, 0, tzinfo=UTC
    )


def test_the_floor_still_holds_because_the_offset_only_moves_later():
    params = {"cron": "0 9 * * *", "jitter_seconds": 600}
    run = _compute_next_run_at(
        params,
        {"poll_interval_seconds": 3600},
        datetime(2026, 11, 24, 8, 30, tzinfo=UTC),
        _FixedRng(0),
    )
    # the 09:00 occurrence is closer than the 1 h floor, so it is skipped
    assert run == datetime(2026, 11, 25, 9, 0, tzinfo=UTC)


# --- 2. anchored to the occurrence, not the run ------------------------------


def test_late_fire_goes_to_tomorrows_window_not_today_again_and_not_a_day_later():
    fired = datetime(2026, 11, 24, 9, 47, tzinfo=UTC)  # 10:47 Berlin, inside the 09-11 window
    run = _compute_next_run_at(DAILY, {}, fired, _FixedRng(0))
    assert run == datetime(2026, 11, 25, 8, 0, tzinfo=UTC)  # tomorrow 09:00 Berlin, never skipped


def test_latest_fire_of_a_twelve_hour_spread_does_not_skip_a_day():
    params = {"cron": "0 9 * * *", "jitter_seconds": 43200}
    fired = datetime(2026, 11, 24, 21, 0, tzinfo=UTC)  # 09:00 + 12 h, the window's last second
    run = _compute_next_run_at(params, {}, fired, _FixedRng(0))
    assert run == datetime(2026, 11, 25, 9, 0, tzinfo=UTC)


def test_every_fire_in_the_window_lands_in_the_next_window():
    for offset in (0, 1, 3600, 7199, 7200):
        fired = datetime(2026, 11, 24, 8, 0, tzinfo=UTC) + timedelta(seconds=offset)
        run = _compute_next_run_at(DAILY, {}, fired, _FixedRng(0))
        assert run == datetime(2026, 11, 25, 8, 0, tzinfo=UTC)


# --- 3. the spread must be smaller than the shortest gap ---------------------


def test_spread_at_or_over_the_shortest_gap_is_refused():
    hourly = "0 * * * *"
    assert max_jitter_seconds(hourly, "UTC", NOW) == 3540
    validate_jitter(hourly, "UTC", 3540, now=NOW)
    for bad in (3541, 3599, 3600, 7200):
        with pytest.raises(CronScheduleError, match="3540 seconds"):
            validate_jitter(hourly, "UTC", bad, now=NOW)


def test_the_shortest_gap_of_an_uneven_cron_is_the_limit():
    # 08:00 and 09:00 on weekdays: 1 h apart, then 23 h
    cron = "0 8,9 * * 1-5"
    assert max_jitter_seconds(cron, "UTC", NOW) == 3540
    with pytest.raises(CronScheduleError):
        validate_jitter(cron, "UTC", 3541, now=NOW)


def test_a_cron_that_runs_too_often_cannot_be_spread():
    with pytest.raises(CronScheduleError, match="too often"):
        validate_jitter("* * * * *", "UTC", 60, now=NOW)


@pytest.mark.parametrize("value", [0, 59, 43201, -1, 1.5, "7200", True])
def test_out_of_range_or_not_a_whole_number_is_refused(value):
    with pytest.raises(CronScheduleError, match="jitter_seconds"):
        validate_jitter("0 9 * * *", "UTC", value, now=NOW)


def test_the_bounds_are_accepted():
    validate_jitter("0 9 * * *", "UTC", 60, now=NOW)
    validate_jitter("0 9 * * *", "UTC", 43200, now=NOW)


# --- 4. jitter_seconds is cron only ------------------------------------------


def test_jitter_with_interval_is_refused_by_the_schedule_model():
    with pytest.raises(ValidationError, match="only valid together with cron"):
        AutomationSchedule(interval_seconds=3600, jitter_seconds=600)
    with pytest.raises(ValidationError, match="only valid together with cron"):
        AutomationSchedule(interval_seconds=3600, cron="0 9 * * *", jitter_seconds=600)


def test_jitter_with_interval_is_refused_at_graph_save():
    problem = scheduled_trigger_params_problem({"interval_seconds": 3600, "jitter_seconds": 600})
    assert problem is not None and problem[0] == "invalid"
    assert "cron" in problem[1]
    assert scheduled_trigger_params_problem({"jitter_seconds": 600}) is not None


def test_graph_save_accepts_a_valid_spread_and_names_the_largest_one():
    assert scheduled_trigger_params_problem(DAILY) is None
    problem = scheduled_trigger_params_problem({"cron": "0 * * * *", "jitter_seconds": 7200})
    assert problem is not None and "largest spread it allows is 3540" in problem[1]


def test_setting_interval_nulls_jitter_like_cron_and_timezone():
    assert "jitter_seconds" in TRIGGER_SCHEDULE_KEYS
    out = normalize_trigger_schedule_override({"interval_seconds": 600})
    assert out["jitter_seconds"] is None and out["cron"] is None
    kept = normalize_trigger_schedule_override({"cron": "0 9 * * *", "jitter_seconds": 600})
    assert kept["jitter_seconds"] == 600


def test_the_scheduler_ignores_a_stored_jitter_on_an_interval_schedule():
    params = {"interval_seconds": 3600, "jitter_seconds": 600}
    assert _compute_next_run_at(params, {}, NOW) == NOW + timedelta(seconds=3600)


def test_the_schedule_model_accepts_and_keeps_a_valid_spread():
    schedule = AutomationSchedule(cron="0 9 * * *", timezone="Europe/Berlin", jitter_seconds=7200)
    assert schedule.jitter_seconds == 7200
    with pytest.raises(ValidationError):
        AutomationSchedule(cron="0 9 * * *", jitter_seconds=86400)
    with pytest.raises(ValidationError):
        AutomationSchedule(cron="0 9 * * *", jitter_seconds=True)


# --- DST ---------------------------------------------------------------------


def test_spread_is_real_elapsed_time_across_a_dst_change():
    # 2027-03-28 is the Berlin spring-forward night (02:00 -> 03:00 local).
    params = {"cron": "30 1 * * *", "timezone": "Europe/Berlin", "jitter_seconds": 7200}
    after = datetime(2027, 3, 27, 23, 0, tzinfo=UTC)
    run = _compute_next_run_at(params, {}, after, _FixedRng(7200))
    # occurrence 01:30 local (00:30 UTC); +2 h elapsed = 02:30 UTC = 04:30 local
    assert run == datetime(2027, 3, 28, 2, 30, tzinfo=UTC)
    assert run.astimezone(BERLIN).hour == 4


# --- 5. the text never reads as a fixed time ----------------------------------


@pytest.mark.parametrize(
    ("cron", "jitter", "expected"),
    [
        ("0 9 * * *", 7200, "Every day between 09:00 and 11:00 (Europe/Berlin)"),
        ("0 9 * * 1", 1800, "Mondays between 09:00 and 09:30 (Europe/Berlin)"),
        ("0 9 * * 1-5", 3600, "Weekdays between 09:00 and 10:00 (Europe/Berlin)"),
        ("0 9 * * 6,0", 3600, "Weekends between 09:00 and 10:00 (Europe/Berlin)"),
        ("0 9 5 * *", 7200, "The 5th of every month between 09:00 and 11:00 (Europe/Berlin)"),
        ("0 23 * * *", 7200, "Every day between 23:00 and 01:00 (Europe/Berlin)"),
        ("0 9 * * *", 90, "Every day between 09:00 and 09:02 (Europe/Berlin)"),
    ],
)
def test_summary_reads_as_a_window(cron, jitter, expected):
    assert describe_cron(cron, "Europe/Berlin", jitter) == expected


def test_custom_cron_with_a_spread_never_reads_as_one_fixed_time():
    text = describe_cron("*/30 9-17 * * 1-5", "Europe/Berlin", 600)
    assert "random time up to 10 min after" in text
    assert " at " not in describe_cron("0 9 * * 1-5", "UTC", 600)


def test_the_step_summary_carries_the_window():
    assert (
        scheduled_step_summary("trigger", DAILY)
        == "Every day between 09:00 and 11:00 (Europe/Berlin)"
    )
    # without a spread it is unchanged
    assert (
        scheduled_step_summary("trigger", {"cron": "0 9 * * *", "timezone": "Europe/Berlin"})
        == "Every day at 09:00 (Europe/Berlin)"
    )


def test_preview_returns_window_starts_and_the_same_summary():
    summary, runs = preview_cron_schedule("0 9 * * *", "Europe/Berlin", NOW, jitter_seconds=7200)
    assert summary == "Every day between 09:00 and 11:00 (Europe/Berlin)"
    assert runs[0] == datetime(2026, 11, 24, 8, 0, tzinfo=UTC)
    assert len(runs) == 3
    with pytest.raises(CronScheduleError, match="largest spread"):
        preview_cron_schedule("0 * * * *", "UTC", NOW, jitter_seconds=7200)


# --- a stored spread that no longer fits is clamped ----------


def test_a_stored_spread_wider_than_its_cron_allows_is_clamped_and_warned(caplog):
    # an instance's own 2 h spread under a blueprint cron that became hourly
    params = {"cron": "0 * * * *", "jitter_seconds": 7200}
    occurrence = datetime(2026, 11, 24, 7, 0, tzinfo=UTC)
    with caplog.at_level("WARNING", logger="backend.automations.scheduler"):
        run = _compute_next_run_at(
            params, {}, NOW, _FixedRng(10**9), log_context="instance X trigger step Y"
        )
    assert run == occurrence + timedelta(seconds=3540)
    assert "instance X trigger step Y" in caplog.text and "clamping" in caplog.text
    assert "0 * * * *" not in caplog.text  # ids only, never the schedule content


def test_a_spread_valid_at_save_time_but_too_wide_on_a_dst_night_is_clamped():
    cron = {"cron": "0 1,3 * * *", "timezone": "America/New_York"}
    far = datetime(2027, 2, 1, 12, 0, tzinfo=UTC)
    validate_jitter(cron["cron"], cron["timezone"], 7140, now=far)  # 2 h gaps all winter
    # 2027-03-14 spring-forward: 01:00 EST (06:00Z) and 03:00 EDT (07:00Z) are 1 h apart
    run = _compute_next_run_at(
        {**cron, "jitter_seconds": 7140},
        {},
        datetime(2027, 3, 13, 12, 0, tzinfo=UTC),
        _FixedRng(10**9),
    )
    assert run == datetime(2027, 3, 14, 6, 0, tzinfo=UTC) + timedelta(seconds=3540)
