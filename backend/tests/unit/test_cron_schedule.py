"""Cron + timezone schedules for the Scheduled trigger: the shared helper
(``backend.schemas.cron_schedule``) and the
scheduler's ``_compute_next_run_at`` built on it."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from backend.automations.scheduler import _compute_next_run_at
from backend.constants import AUTOMATION_MIN_POLL_INTERVAL_SECONDS
from backend.schemas.cron_schedule import (
    CronScheduleError,
    describe_cron,
    next_cron_occurrences,
    preview_cron_schedule,
    validate_cron_schedule,
)

BERLIN = ZoneInfo("Europe/Berlin")


def _local(dt: datetime, zone: ZoneInfo = BERLIN) -> datetime:
    return dt.astimezone(zone)


# --- next run: weekly / weekday / monthly / daily ---------------------------


def test_weekly_next_run_is_the_next_monday_in_utc():
    now = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)  # a Tuesday
    result = _compute_next_run_at({"cron": "0 9 * * 1"}, {}, now)
    assert result == datetime(2026, 11, 23, 9, 0, tzinfo=UTC)
    assert result.tzinfo is not None and result.utcoffset() == timedelta(0)


def test_weekday_expression_skips_the_weekend():
    friday_evening = datetime(2026, 11, 20, 18, 0, tzinfo=UTC)
    result = _compute_next_run_at({"cron": "30 8 * * 1-5"}, {}, friday_evening)
    assert result == datetime(2026, 11, 23, 8, 30, tzinfo=UTC)  # Monday


def test_monthly_expression_picks_the_first_of_next_month():
    now = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)
    assert _compute_next_run_at({"cron": "0 6 1 * *"}, {}, now) == datetime(
        2026, 12, 1, 6, 0, tzinfo=UTC
    )


def test_daily_cron_today_when_still_ahead_tomorrow_when_passed():
    now = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    assert _compute_next_run_at({"cron": "0 11 * * *"}, {}, now) == datetime(
        2026, 1, 1, 11, 0, tzinfo=UTC
    )
    assert _compute_next_run_at({"cron": "0 9 * * *"}, {}, now) == datetime(
        2026, 1, 2, 9, 0, tzinfo=UTC
    )


def test_timezone_shifts_the_utc_result_and_follows_dst():
    # Mondays 09:00 Berlin: UTC+1 in winter, UTC+2 in summer.
    winter = _compute_next_run_at(
        {"cron": "0 9 * * 1", "timezone": "Europe/Berlin"}, {}, datetime(2026, 11, 17, tzinfo=UTC)
    )
    summer = _compute_next_run_at(
        {"cron": "0 9 * * 1", "timezone": "Europe/Berlin"}, {}, datetime(2027, 6, 8, tzinfo=UTC)
    )
    assert winter == datetime(2026, 11, 23, 8, 0, tzinfo=UTC)
    assert summer == datetime(2027, 6, 14, 7, 0, tzinfo=UTC)
    assert _local(winter).hour == 9 and _local(summer).hour == 9


def test_missing_timezone_is_utc():
    now = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)
    assert _compute_next_run_at({"cron": "0 9 * * *"}, {}, now) == _compute_next_run_at(
        {"cron": "0 9 * * *", "timezone": "UTC"}, {}, now
    )
    assert _compute_next_run_at({"cron": "0 9 * * *", "timezone": None}, {}, now) == datetime(
        2026, 11, 18, 9, 0, tzinfo=UTC
    )


def test_naive_from_time_is_read_as_utc():
    now = datetime(2026, 11, 17, 10, 0)
    assert _compute_next_run_at({"cron": "0 11 * * *"}, {}, now) == datetime(
        2026, 11, 17, 11, 0, tzinfo=UTC
    )


# --- DST (Europe/Berlin: 2027-03-28 spring forward, 2027-10-31 fall back) -----


def test_spring_forward_a_time_in_the_gap_runs_at_the_first_valid_time_after_it():
    # 02:30 does not exist on 2027-03-28 in Berlin (02:00 jumps to 03:00).
    after = datetime(2027, 3, 27, 12, 0, tzinfo=UTC)
    runs = next_cron_occurrences("30 2 * * *", "Europe/Berlin", after, count=3)
    assert _local(runs[0]) == datetime(2027, 3, 28, 3, 0, tzinfo=BERLIN)
    assert runs[0] == datetime(2027, 3, 28, 1, 0, tzinfo=UTC)
    # Back on 02:30 local (= 00:30 UTC, CEST) the next day.
    assert _local(runs[1]) == datetime(2027, 3, 29, 2, 30, tzinfo=BERLIN)
    assert runs[1] == datetime(2027, 3, 29, 0, 30, tzinfo=UTC)
    assert runs[2] == datetime(2027, 3, 30, 0, 30, tzinfo=UTC)


def test_spring_forward_a_time_after_the_gap_is_unaffected():
    after = datetime(2027, 3, 27, 12, 0, tzinfo=UTC)
    runs = next_cron_occurrences("30 3 * * *", "Europe/Berlin", after, count=2)
    assert runs[0] == datetime(2027, 3, 28, 1, 30, tzinfo=UTC)  # 03:30 CEST
    assert runs[1] == datetime(2027, 3, 29, 1, 30, tzinfo=UTC)


def test_fall_back_a_time_in_the_overlap_runs_once_at_its_first_occurrence():
    # 02:30 happens twice on 2027-10-31 in Berlin; the schedule runs it once.
    after = datetime(2027, 10, 30, 12, 0, tzinfo=UTC)
    runs = next_cron_occurrences("30 2 * * *", "Europe/Berlin", after, count=3)
    assert runs[0] == datetime(2027, 10, 31, 0, 30, tzinfo=UTC)  # first 02:30, CEST
    assert runs[1] == datetime(2027, 11, 1, 1, 30, tzinfo=UTC)  # 02:30 CET
    assert runs[2] == datetime(2027, 11, 2, 1, 30, tzinfo=UTC)
    assert [_local(r).hour for r in runs] == [2, 2, 2]


def test_fall_back_an_every_30_minutes_expression_runs_through_both_passes():
    after = datetime(2027, 10, 30, 23, 45, tzinfo=UTC)  # 01:45 CEST on the 31st
    runs = next_cron_occurrences("*/30 2 * * *", "Europe/Berlin", after, count=4)
    assert runs == [
        datetime(2027, 10, 31, 0, 0, tzinfo=UTC),  # 02:00 CEST
        datetime(2027, 10, 31, 0, 30, tzinfo=UTC),  # 02:30 CEST
        datetime(2027, 10, 31, 1, 0, tzinfo=UTC),  # 02:00 CET (second pass)
        datetime(2027, 10, 31, 1, 30, tzinfo=UTC),  # 02:30 CET
    ]


# --- the minimum-gap floor --------------------------------------------------


def test_floor_skips_occurrences_closer_than_the_floor():
    now = datetime(2026, 11, 17, 10, 0, 30, tzinfo=UTC)
    # Next minute is 30 s away: closer than the 60 s floor, so it is skipped.
    result = _compute_next_run_at({"cron": "* * * * *"}, {}, now)
    assert result == datetime(2026, 11, 17, 10, 2, 0, tzinfo=UTC)
    assert (result - now).total_seconds() >= AUTOMATION_MIN_POLL_INTERVAL_SECONDS


def test_floor_keeps_an_occurrence_exactly_floor_seconds_away():
    now = datetime(2026, 11, 17, 10, 0, 0, tzinfo=UTC)
    assert _compute_next_run_at({"cron": "* * * * *"}, {}, now) == datetime(
        2026, 11, 17, 10, 1, 0, tzinfo=UTC
    )


def test_block_cap_raises_the_floor():
    now = datetime(2026, 11, 17, 10, 0, 0, tzinfo=UTC)
    result = _compute_next_run_at({"cron": "* * * * *"}, {"poll_interval_seconds": 300}, now)
    assert result == datetime(2026, 11, 17, 10, 5, 0, tzinfo=UTC)


def test_a_daily_cron_just_ahead_of_a_large_floor_moves_to_the_next_day():
    now = datetime(2026, 11, 17, 8, 58, 0, tzinfo=UTC)
    result = _compute_next_run_at({"cron": "0 9 * * *"}, {"poll_interval_seconds": 300}, now)
    assert result == datetime(2026, 11, 18, 9, 0, tzinfo=UTC)


# --- precedence and degrading ----------------------------------------------


def test_interval_seconds_wins_over_cron():
    now = datetime(2026, 11, 17, 10, 0, 0, tzinfo=UTC)
    result = _compute_next_run_at({"interval_seconds": 3600, "cron": "0 9 * * *"}, {}, now)
    assert result == now + timedelta(hours=1)


def test_a_null_interval_lets_cron_apply():
    now = datetime(2026, 11, 17, 10, 0, 0, tzinfo=UTC)
    result = _compute_next_run_at(
        {"interval_seconds": None, "cron": "0 11 * * *", "timezone": None}, {}, now
    )
    assert result == datetime(2026, 11, 17, 11, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "params",
    [
        {"cron": "garbage"},
        {"cron": "0 25 * * *"},
        {"cron": "0 0 30 2 *"},
        {"cron": ""},
        {"cron": 5},
        {"cron": "0 9 * * *", "timezone": "Mars/Olympus"},
        {"cron": "0 9 * * *", "timezone": 7},
    ],
)
def test_a_bad_db_written_value_degrades_to_event_driven_with_a_warning(params, caplog):
    now = datetime(2026, 11, 17, 10, 0, 0, tzinfo=UTC)
    with caplog.at_level(logging.WARNING, logger="backend.automations.scheduler"):
        result = _compute_next_run_at(params, {}, now)
    assert result is None
    assert any("event-driven" in r.getMessage() for r in caplog.records)


def test_the_retired_daily_at_key_alone_is_event_driven():
    now = datetime(2026, 11, 17, 10, 0, 0, tzinfo=UTC)
    assert _compute_next_run_at({"daily_at": "11:00"}, {}, now) is None


# --- validation helper ------------------------------------------------------


@pytest.mark.parametrize(
    ("cron", "timezone", "needle"),
    [
        ("nope", None, "cron"),
        ("0 0 30 2 *", None, "cron"),
        ("0 9 * * *", "Not/AZone", "timezone"),
        ("0 9 * * *", "", "timezone"),
    ],
)
def test_validate_cron_schedule_refuses(cron, timezone, needle):
    with pytest.raises(CronScheduleError) as info:
        validate_cron_schedule(cron, timezone)
    assert needle in str(info.value)


def test_validate_cron_schedule_accepts_a_leap_day_with_a_future_occurrence():
    validate_cron_schedule("0 0 29 2 *", "UTC", now=datetime(2026, 11, 17, tzinfo=UTC))


# --- preview + summary ------------------------------------------------------


def test_preview_returns_three_runs_in_order_and_the_summary():
    now = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)
    summary, runs = preview_cron_schedule("0 9 * * 1", "Europe/Berlin", now)
    assert summary == "Mondays at 09:00 (Europe/Berlin)"
    assert runs == [
        datetime(2026, 11, 23, 8, 0, tzinfo=UTC),
        datetime(2026, 11, 30, 8, 0, tzinfo=UTC),
        datetime(2026, 12, 7, 8, 0, tzinfo=UTC),
    ]


def test_preview_first_run_equals_what_the_scheduler_would_store():
    now = datetime(2026, 11, 17, 10, 0, 30, tzinfo=UTC)
    params = {"cron": "*/7 * * * *", "timezone": "Asia/Kolkata"}
    _summary, runs = preview_cron_schedule(
        params["cron"],
        params["timezone"],
        now,
        min_gap_seconds=AUTOMATION_MIN_POLL_INTERVAL_SECONDS,
    )
    assert runs[0] == _compute_next_run_at(params, {}, now)


@pytest.mark.parametrize(
    ("cron", "expected"),
    [
        ("0 9 * * *", "Every day at 09:00 (UTC)"),
        ("30 8 * * 1-5", "Weekdays at 08:30 (UTC)"),
        ("0 10 * * 0,6", "Weekends at 10:00 (UTC)"),
        ("0 10 * * 6,7", "Weekends at 10:00 (UTC)"),
        # Both spellings of Sunday are Sunday, not the weekend.
        ("0 9 * * 0,7", "Sundays at 09:00 (UTC)"),
        ("0 9 * * 7", "Sundays at 09:00 (UTC)"),
        ("0 9 * * 1-3", "Mondays, Tuesdays and Wednesdays at 09:00 (UTC)"),
        ("0 9 * * 1-4,6", "Mondays, Tuesdays, Wednesdays, Thursdays and Saturdays at 09:00 (UTC)"),
        ("0 9 * * 0-2", "Mondays, Tuesdays and Sundays at 09:00 (UTC)"),
        ("0 9 * * 0,5,6", "Fridays, Saturdays and Sundays at 09:00 (UTC)"),
        ("0 9 * * 5-7", "Fridays, Saturdays and Sundays at 09:00 (UTC)"),
        ("0 9 * * 1-7", "Every day at 09:00 (UTC)"),
        ("0 9 * * 1,2,3,4,5", "Weekdays at 09:00 (UTC)"),
        ("0 9 * * MON-WED", "Mondays, Tuesdays and Wednesdays at 09:00 (UTC)"),
        # A wrapping range is not valid cron: left as the raw text.
        ("0 9 * * 5-1", "0 9 * * 5-1 (UTC)"),
        ("0 9 * * 1-5/2", "0 9 * * 1-5/2 (UTC)"),
        ("0 9 * * 1", "Mondays at 09:00 (UTC)"),
        ("0 9 * * 1,3,5", "Mondays, Wednesdays and Fridays at 09:00 (UTC)"),
        ("5 7 1 * *", "The 1st of every month at 07:05 (UTC)"),
        ("0 7 22 * *", "The 22nd of every month at 07:00 (UTC)"),
        ("0 7 13 * *", "The 13th of every month at 07:00 (UTC)"),
        ("*/15 * * * *", "*/15 * * * * (UTC)"),
        ("0 9 * 6 *", "0 9 * 6 * (UTC)"),
    ],
)
def test_describe_cron(cron, expected):
    assert describe_cron(cron) == expected


# --- regression cases ------------------------------------


@pytest.mark.parametrize(
    ("cron", "zone", "start", "expected"),
    [
        # Starting INSIDE the second pass of the repeated hour: the first-pass
        # occurrence is behind us and must not be returned.
        (
            "45 2 * * *",
            "Europe/Berlin",
            datetime(2027, 10, 31, 1, 5, tzinfo=UTC),  # 02:05 CET, second pass
            datetime(2027, 11, 1, 1, 45, tzinfo=UTC),
        ),
        (
            "30 1 * * *",
            "America/New_York",
            datetime(2027, 11, 7, 6, 5, tzinfo=UTC),  # 01:05 EST, second pass
            datetime(2027, 11, 8, 6, 30, tzinfo=UTC),
        ),
    ],
)
def test_start_inside_the_second_pass_of_a_fall_back_hour_never_goes_backwards(
    cron, zone, start, expected
):
    result = _compute_next_run_at({"cron": cron, "timezone": zone}, {}, start)
    assert result > start
    assert result == expected
    assert next_cron_occurrences(cron, zone, start, count=1)[0] == expected


@pytest.mark.parametrize(
    ("cron", "zone", "day_start", "local_day"),
    [
        ("45 2 * * *", "Europe/Berlin", datetime(2027, 10, 30, 12, 0, tzinfo=UTC), 31),
        ("30 1 * * *", "America/New_York", datetime(2027, 11, 6, 12, 0, tzinfo=UTC), 7),
    ],
)
def test_the_overlap_time_runs_exactly_once_when_the_scheduler_chains_runs(
    cron, zone, day_start, local_day
):
    # What the scheduler does: after each run, the next one is computed from it.
    runs, t = [], day_start
    for _ in range(4):
        t = _compute_next_run_at({"cron": cron, "timezone": zone}, {}, t)
        assert not runs or t > runs[-1]
        runs.append(t)
    local = ZoneInfo(zone)
    on_day = [r for r in runs if r.astimezone(local).day == local_day]
    assert len(on_day) == 1
    # And a run that finishes inside the second pass does not re-run it.
    second_pass = on_day[0] + timedelta(minutes=70)
    assert _compute_next_run_at({"cron": cron, "timezone": zone}, {}, second_pass) > second_pass
    following = _compute_next_run_at({"cron": cron, "timezone": zone}, {}, second_pass)
    assert following.astimezone(local).date() == on_day[0].astimezone(local).date() + timedelta(
        days=1
    )


def test_an_every_minute_cron_started_in_the_second_pass_still_moves_forward():
    start = datetime(2027, 10, 31, 1, 10, tzinfo=UTC)
    runs = next_cron_occurrences("* 2 * * *", "Europe/Berlin", start, count=3)
    assert runs[0] >= start
    assert runs == sorted(runs) and len(set(runs)) == 3


@pytest.mark.parametrize("cron", ["* * * * * *", "30 0 9 * * *", "0 9 * *", "0 9 * * * * *", "  "])
def test_anything_but_exactly_five_fields_is_refused(cron):
    with pytest.raises(CronScheduleError) as info:
        validate_cron_schedule(cron, "UTC")
    assert "cron" in str(info.value)
    assert _compute_next_run_at({"cron": cron}, {}, datetime(2026, 11, 17, tzinfo=UTC)) is None


def test_an_overlong_cron_or_timezone_is_refused_and_the_message_stays_short():
    long_text = "9" * 5000
    for cron, zone in [(long_text, None), ("0 9 * * *", long_text)]:
        with pytest.raises(CronScheduleError) as info:
            validate_cron_schedule(cron, zone)
        assert len(str(info.value)) < 300
        assert long_text not in str(info.value)
    with pytest.raises(CronScheduleError) as info:
        validate_cron_schedule("0 9 * * " + "x" * 3000, "UTC")
    assert len(str(info.value)) < 300
    with pytest.raises(CronScheduleError) as info:
        validate_cron_schedule("0 9 * * *", "Not/" + "Z" * 100)
    assert len(str(info.value)) < 300


@pytest.mark.parametrize("cron", ["* * * * *", "*/1 * * * *", "*/7 * * * *", "0 9 * * 1"])
def test_the_preview_matches_the_scheduler_run_after_run(cron):
    now = datetime(2026, 11, 17, 12, 0, 0, tzinfo=UTC)
    params = {"cron": cron, "timezone": "Europe/Berlin"}
    _summary, preview = preview_cron_schedule(
        cron, "Europe/Berlin", now, min_gap_seconds=AUTOMATION_MIN_POLL_INTERVAL_SECONDS
    )
    actual, t = [], now
    for _ in range(3):
        t = _compute_next_run_at(params, {}, from_time=t)
        actual.append(t)
    assert preview == actual


def test_scheduled_step_summary_follows_the_scheduler_precedence():
    from backend.schemas.cron_schedule import scheduled_step_summary

    cron = {"cron": "0 9 * * 1", "timezone": "Europe/Berlin"}
    assert scheduled_step_summary("trigger", cron) == "Mondays at 09:00 (Europe/Berlin)"
    assert scheduled_step_summary("trigger", {"cron": "0 9 * * 1"}) == "Mondays at 09:00 (UTC)"
    # interval_seconds wins over cron: no cron summary, the card keeps "every N".
    assert scheduled_step_summary("trigger", {**cron, "interval_seconds": 3600}) is None
    assert scheduled_step_summary("trigger", {"interval_seconds": 3600}) is None
    assert scheduled_step_summary("trigger", {}) is None
    assert scheduled_step_summary("action", cron) is None


def test_both_step_response_models_serialise_the_summary():
    from uuid import uuid4

    from backend.schemas.automation_blueprints_admin import BlueprintAdminStepOut
    from backend.schemas.automations import AutomationStepOut

    for model in (AutomationStepOut, BlueprintAdminStepOut):
        step = model(
            id=uuid4(),
            block_id=uuid4(),
            role="trigger",
            position=0,
            params={"cron": "0 9 * * 1-3", "timezone": "Europe/Berlin"},
        )
        assert (
            step.model_dump()["schedule_summary"]
            == "Mondays, Tuesdays and Wednesdays at 09:00 (Europe/Berlin)"
        )


@pytest.mark.parametrize("digit", ["\u00b2", "\u0663", "\u2460"])
def test_non_ascii_digits_never_crash_the_describer_or_the_parser(digit):
    """str.isdigit() is true for these, int() refuses them: they must read as
    plain text and an unparseable cron, never raise out of a response field."""
    from backend.schemas.cron_schedule import scheduled_step_summary

    for cron in (f"0 9 * * {digit}", f"{digit} 9 * * *", f"0 9 {digit} * *", f"0 9 * * 1-{digit}"):
        assert describe_cron(cron) == f"{cron} (UTC)"
        assert scheduled_step_summary("trigger", {"cron": cron}) == f"{cron} (UTC)"
        with pytest.raises(CronScheduleError):
            next_cron_occurrences(cron, "UTC", datetime(2026, 11, 17, tzinfo=UTC))
        with pytest.raises(CronScheduleError):
            preview_cron_schedule(cron, "UTC", datetime(2026, 11, 17, tzinfo=UTC))


def test_scheduled_step_summary_never_raises(monkeypatch):
    from backend.schemas import cron_schedule
    from backend.schemas.cron_schedule import scheduled_step_summary

    def boom(*_a, **_k):
        raise ValueError("boom")

    monkeypatch.setattr(cron_schedule, "describe_cron", boom)
    assert scheduled_step_summary("trigger", {"cron": "0 9 * * *"}) is None
    assert scheduled_step_summary("trigger", {"cron": 5, "timezone": object()}) is None
