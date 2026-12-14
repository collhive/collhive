"""Cron schedules for the Scheduled trigger (decision 2026-11-17).

ONE module for everything about a ``cron`` + ``timezone`` pair, shared by the
three places that must never disagree: save-time validation
(``backend.schemas.automations.AutomationSchedule`` and
``backend.automations.graph_validation``), the scheduler's next-run
computation (``backend.automations.scheduler._compute_next_run_at``) and the
editor's preview endpoint (``POST /api/automations/schedule/preview``).

* ``cron`` is a standard 5-field expression (minute hour day-of-month month
  day-of-week), parsed by ``cronsim``.
* ``timezone`` is an IANA name (stdlib ``zoneinfo``; ``tzdata`` is a runtime
  dependency so the zone database never depends on the base image). A schedule
  without a ``timezone`` is read in UTC.
* The next occurrence is worked out in that zone and returned in UTC.
  Daylight-saving rules are cronsim's: a fixed time inside a spring-forward gap
  runs at the first valid time after it (``30 2 * * *`` in America/New_York on
  2027-03-14 runs at 03:00 local); a fixed time inside a fall-back overlap runs
  once, the first time it occurs; an every-N-minutes or hourly expression runs
  through both passes of the repeated hour.

* ``jitter_seconds`` spreads a cron schedule: each run lands at a
  uniformly random whole second in ``[occurrence, occurrence + jitter_seconds]``.
  The offset is a ``timedelta`` on the UTC instant, so a spread is real elapsed
  time; the window's END, shown in the schedule's zone, may therefore read an
  hour off the wall-clock arithmetic on a daylight-saving night (accepted).

Pure functions: no database, no clock except what the caller passes. The one
random draw (``jittered_run_at``) takes its generator as an argument.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cronsim import CronSim, CronSimError

from backend.constants import AUTOMATION_MIN_POLL_INTERVAL_SECONDS

DEFAULT_SCHEDULE_TIMEZONE = "UTC"

_DAY_NAMES = {
    0: "Sundays",
    1: "Mondays",
    2: "Tuesdays",
    3: "Wednesdays",
    4: "Thursdays",
    5: "Fridays",
    6: "Saturdays",
    7: "Sundays",
}


DAILY_AT_RETIRED_MESSAGE = (
    'daily_at is no longer supported — use cron (e.g. "0 9 * * *" for every day at '
    "09:00) with an optional timezone (an IANA name such as America/New_York; default UTC)."
)


class CronScheduleError(ValueError):
    """A cron/timezone pair the scheduler cannot run. ``str(exc)`` is a
    message that names ``cron`` (or ``timezone``) and is safe to show a user."""


# Longest cron / timezone text the shared module will look at: a real expression is a few dozen
# characters and the longest IANA
# name is 32. Anything longer is refused before cronsim or zoneinfo see it, and
# an error message never echoes more than a short prefix of the input.
MAX_CRON_LENGTH = 128
MAX_TIMEZONE_LENGTH = 128
_ECHO_LENGTH = 40

# Consecutive occurrences the earlier-than-the-start skip may pass (a fall-back
# overlap re-yields a handful; an every-minute expression yields up to 60).
_MAX_SKIPPED_OCCURRENCES = 200


def short_repr(value: object) -> str:
    """``repr(value)`` cut to a short prefix, for error messages."""
    text = repr(value)
    return text if len(text) <= _ECHO_LENGTH else text[:_ECHO_LENGTH] + "…"


def _resolve_zone(timezone: object) -> ZoneInfo:
    name = DEFAULT_SCHEDULE_TIMEZONE if timezone is None else timezone
    if not isinstance(name, str) or not name.strip():
        raise CronScheduleError(f"timezone {short_repr(name)} is not a known IANA timezone name.")
    if len(name) > MAX_TIMEZONE_LENGTH:
        raise CronScheduleError(
            f"timezone is too long (at most {MAX_TIMEZONE_LENGTH} characters): {short_repr(name)}"
        )
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise CronScheduleError(
            f"timezone {short_repr(name)} is not a known IANA timezone name "
            "(e.g. America/New_York)."
        ) from None


def _iterator(cron: object, zone: ZoneInfo, after: datetime) -> CronSim:
    if not isinstance(cron, str) or not cron.strip():
        raise CronScheduleError("cron must be a 5-field expression such as '0 9 * * 1'.")
    if len(cron) > MAX_CRON_LENGTH:
        raise CronScheduleError(
            f"cron is too long (at most {MAX_CRON_LENGTH} characters): {short_repr(cron)}"
        )
    # Exactly five fields: cronsim also reads a six-field expression with a
    # leading seconds field, which the scheduler's minute grid cannot honour.
    if len(cron.split()) != 5:
        raise CronScheduleError(
            f"cron {short_repr(cron)} must have exactly 5 fields "
            "(minute hour day-of-month month day-of-week)."
        )
    try:
        return CronSim(cron.strip(), after.astimezone(zone))
    except CronSimError as exc:
        raise CronScheduleError(
            f"cron {short_repr(cron)} is not a valid 5-field expression "
            f"(minute hour day-of-month month day-of-week): {exc}."
        ) from None


def _next_utc(it: CronSim, cron: str) -> datetime:
    try:
        return next(it).astimezone(UTC)
    except (StopIteration, CronSimError, OverflowError, ValueError):
        raise CronScheduleError(f"cron {short_repr(cron)} never fires.") from None


def next_cron_occurrences(
    cron: object,
    timezone: object,
    after: datetime,
    *,
    count: int = 1,
    min_gap_seconds: float = 0,
) -> list[datetime]:
    """The next *count* occurrences of *cron*, read in *timezone*, as UTC.

    The first is the earliest occurrence at least *min_gap_seconds* after
    *after* (the scheduler's minimum-gap floor: closer ones are skipped);
    later ones follow it in order, each strictly later than the one before,
    with no gap rule between them.

    Every result is compared in UTC, never as a local wall time: when the
    start itself falls in the SECOND pass of a fall-back hour, cronsim yields
    the first-pass occurrence of the repeated time, which is earlier than the
    start, and that one is skipped. So a fixed time inside a fall-back overlap
    runs exactly once per day (at its first pass), never again in the second.

    Raises ``CronScheduleError`` for an unparseable cron, an unknown zone or
    an expression with no future occurrence.
    """
    zone = _resolve_zone(timezone)
    if after.tzinfo is None:
        after = after.replace(tzinfo=UTC)
    # Earliest acceptable result: at least the gap after `after`. cronsim yields
    # strictly after its start, so starting one microsecond before it keeps an
    # occurrence exactly gap seconds away.
    earliest = after + timedelta(seconds=min_gap_seconds)
    it = _iterator(cron, zone, earliest - timedelta(microseconds=1))
    assert isinstance(cron, str)
    results: list[datetime] = []
    skipped = 0
    while len(results) < max(1, count):
        occurrence = _next_utc(it, cron)
        if occurrence < earliest:
            skipped += 1
            if skipped > _MAX_SKIPPED_OCCURRENCES:
                raise CronScheduleError(f"cron {short_repr(cron)} never fires.")
            continue
        skipped = 0
        results.append(occurrence)
        earliest = occurrence + timedelta(microseconds=1)
    return results


def validate_cron_schedule(cron: object, timezone: object, *, now: datetime | None = None) -> None:
    """Raise ``CronScheduleError`` unless *cron* parses and has a future
    occurrence in *timezone*. Used at save time, never mid-run."""
    next_cron_occurrences(cron, timezone, now or datetime.now(UTC))


# --- spread -----------------------------------------------------

MIN_JITTER_SECONDS = 60
MAX_JITTER_SECONDS = 43200  # 12 hours
# How many consecutive occurrences are read to find the schedule's shortest gap.
JITTER_GAP_CHECK_COUNT = 50

_SYSTEM_RANDOM = random.SystemRandom()
_FLOOR = int(AUTOMATION_MIN_POLL_INTERVAL_SECONDS)


def _duration_text(seconds: int) -> str:
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    parts = []
    if hours:
        parts.append(f"{hours} h")
    if minutes or not hours:
        parts.append(f"{minutes} min")
    return " ".join(parts)


def coerce_jitter_seconds(value: object) -> int | None:
    """*value* as a whole number of seconds, or ``None`` when it is not one
    (a bool, a fraction, text). Range is not judged here."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def max_jitter_seconds(cron: object, timezone: object, now: datetime | None = None) -> int:
    """The largest spread *cron* in *timezone* allows: the shortest gap between
    its next ``JITTER_GAP_CHECK_COUNT`` consecutive occurrences minus the
    scheduler's minimum gap (``AUTOMATION_MIN_POLL_INTERVAL_SECONDS``), so one
    run's window never reaches the next and the floor added after a run
    cannot push the next occurrence past its own window; capped at
    ``MAX_JITTER_SECONDS``. May be below ``MIN_JITTER_SECONDS`` for a schedule
    that runs too often to be spread at all."""
    occurrences = next_cron_occurrences(
        cron, timezone, now or datetime.now(UTC), count=JITTER_GAP_CHECK_COUNT
    )
    gaps = [
        int((b - a).total_seconds()) for a, b in zip(occurrences, occurrences[1:], strict=False)
    ]
    shortest = min(gaps) if gaps else MAX_JITTER_SECONDS + 1
    return min(MAX_JITTER_SECONDS, shortest - _FLOOR)


def validate_jitter(
    cron: object, timezone: object, jitter_seconds: object, *, now: datetime | None = None
) -> None:
    """Raise ``CronScheduleError`` unless *jitter_seconds* is a whole number of
    seconds from ``MIN_JITTER_SECONDS`` to ``MAX_JITTER_SECONDS`` that is
    at least the minimum gap smaller than the shortest gap between consecutive occurrences of *cron*
    (read over the next ``JITTER_GAP_CHECK_COUNT``, in its zone). The message
    names the largest spread the schedule allows. *cron* must already be
    valid."""
    jitter = coerce_jitter_seconds(jitter_seconds)
    if jitter is None:
        raise CronScheduleError(
            f"jitter_seconds {short_repr(jitter_seconds)} must be a whole number of seconds."
        )
    if jitter < MIN_JITTER_SECONDS or jitter > MAX_JITTER_SECONDS:
        raise CronScheduleError(
            f"jitter_seconds must be from {MIN_JITTER_SECONDS} to {MAX_JITTER_SECONDS} "
            f"seconds ({_duration_text(MAX_JITTER_SECONDS)}), not {jitter}."
        )
    largest = max_jitter_seconds(cron, timezone, now)
    if jitter > largest:
        if largest < MIN_JITTER_SECONDS:
            raise CronScheduleError(
                "jitter_seconds cannot be used: this cron runs too often to spread "
                f"(its runs are less than {MIN_JITTER_SECONDS + _FLOOR} seconds apart)."
            )
        raise CronScheduleError(
            f"jitter_seconds {jitter} is too close to the shortest gap between runs of this "
            f"cron (the spread plus the {_FLOOR} s minimum gap must fit inside it); "
            f"the largest spread it allows is {largest} seconds ({_duration_text(largest)})."
        )


def jittered_run_at(
    occurrence: datetime, jitter_seconds: int, rng: random.Random | None = None
) -> datetime:
    """A uniformly random whole second in
    ``[occurrence, occurrence + jitter_seconds]``. *rng* defaults to a module
    ``SystemRandom``; tests pass a seeded ``random.Random``."""
    offset = (rng or _SYSTEM_RANDOM).randint(0, jitter_seconds)
    return occurrence + timedelta(seconds=offset)


def _plain_int(field: str) -> int | None:
    # ASCII digits only: str.isdigit() is also true for "²", "٣" or "①", which
    # int() then refuses (or reads as a different number).
    return int(field) if field.isascii() and field.isdigit() else None


_DAY_ABBREVIATIONS = {"SUN": 0, "MON": 1, "TUE": 2, "WED": 3, "THU": 4, "FRI": 5, "SAT": 6}


def _day_number(token: str) -> int | None:
    number = _plain_int(token)
    if number is None:
        number = _DAY_ABBREVIATIONS.get(token.upper())
    return number if number is not None and 0 <= number <= 7 else None


def _parse_day_of_week(field: str) -> set[int] | None:
    """The weekdays (0 = Sunday .. 6) a plain day-of-week field names, or
    ``None`` for anything with a step, ``*`` or an unreadable part. ``a-b``
    ranges and comma lists are expanded; 7 is Sunday. A range that wraps
    (``5-1``) is not valid cron and is not described."""
    days: set[int] = set()
    for part in field.split(","):
        low, dash, high = part.partition("-")
        start = _day_number(low)
        end = _day_number(high) if dash else start
        if start is None or end is None or start > end:
            return None
        days.update(d % 7 for d in range(start, end + 1))
    return days


def describe_cron(cron: str, timezone: str | None = None, jitter_seconds: int | None = None) -> str:
    """A plain-English description of *cron* in *timezone*.

    Hand-written for the shapes the editor's presets produce (daily, weekly,
    weekdays, monthly); anything else falls back to the raw expression, so the
    text is never wrong, only less friendly.

    With *jitter_seconds* the time reads as a window, "Every day
    between 09:00 and 11:00 (America/New_York)", the end being the start plus the
    spread rounded up to the minute ("between 23:00 and 01:00" crosses
    midnight); the raw-expression fallback gains "at a random time up to N
    after" so it never reads as one fixed time.
    """
    zone_name = timezone or DEFAULT_SCHEDULE_TIMEZONE
    jitter = coerce_jitter_seconds(jitter_seconds)
    if jitter is not None and jitter <= 0:
        jitter = None
    fields = cron.split()

    def raw() -> str:
        if jitter is None:
            return f"{cron} ({zone_name})"
        return f"{cron} ({zone_name}), at a random time up to {_duration_text(jitter)} after"

    if len(fields) != 5:
        return raw()
    minute, hour, dom, month, dow = fields
    mm, hh = _plain_int(minute), _plain_int(hour)
    if mm is None or hh is None or not (0 <= mm <= 59 and 0 <= hh <= 23):
        return raw()
    if jitter is None:
        clock = f"at {hh:02d}:{mm:02d} ({zone_name})"
    else:
        end = (hh * 60 + mm + -(-jitter // 60)) % (24 * 60)
        clock = f"between {hh:02d}:{mm:02d} and {end // 60:02d}:{end % 60:02d} ({zone_name})"
    if dom == "*" and month == "*":
        if dow == "*":
            return f"Every day {clock}"
        weekdays = _parse_day_of_week(dow)
        if weekdays is None:
            return raw()
        if weekdays == {1, 2, 3, 4, 5}:
            return f"Weekdays {clock}"
        if weekdays == {6, 0}:
            return f"Weekends {clock}"
        if len(weekdays) == 7:
            return f"Every day {clock}"
        # Monday first, Sunday last.
        names = [_DAY_NAMES[d] for d in (1, 2, 3, 4, 5, 6, 0) if d in weekdays]
        if len(names) == 1:
            return f"{names[0]} {clock}"
        return f"{', '.join(names[:-1])} and {names[-1]} {clock}"
    if month == "*" and dow == "*":
        day = _plain_int(dom)
        if day is not None and 1 <= day <= 31:
            if day % 10 == 1 and day != 11:
                ordinal = f"{day}st"
            elif day % 10 == 2 and day != 12:
                ordinal = f"{day}nd"
            elif day % 10 == 3 and day != 13:
                ordinal = f"{day}rd"
            else:
                ordinal = f"{day}th"
            return f"The {ordinal} of every month {clock}"
    return raw()


SCHEDULE_PREVIEW_COUNT = 3


def preview_cron_schedule(
    cron: object,
    timezone: object,
    now: datetime,
    *,
    min_gap_seconds: float = 0,
    jitter_seconds: object = None,
) -> tuple[str, list[datetime]]:
    """``(summary, next_runs)`` for the editor: a plain-English description and
    the next ``SCHEDULE_PREVIEW_COUNT`` UTC run times, computed by
    ``next_cron_occurrences`` — the function the scheduler calls — applied
    iteratively the way the scheduler applies it after each run. Raises
    ``CronScheduleError`` for a schedule that cannot run."""
    # Simulate the scheduler: each run is the next occurrence at least the
    # floor after the PREVIOUS run (what `_compute_next_run_at` stores after a
    # run), so the two agree even for an every-minute expression.
    # With a spread the times are the window STARTS (the cron
    # occurrences): the real run is random inside [start, start + jitter], so
    # the caller shows each as a window, never as a time.
    if jitter_seconds is not None:
        validate_cron_schedule(cron, timezone, now=now)
        validate_jitter(cron, timezone, jitter_seconds, now=now)
    runs: list[datetime] = []
    base = now
    for index in range(SCHEDULE_PREVIEW_COUNT):
        # Later runs always move forward, even with no floor.
        gap = min_gap_seconds if index == 0 else max(min_gap_seconds, 1.0)
        base = next_cron_occurrences(cron, timezone, base, min_gap_seconds=gap)[0]
        runs.append(base)
    assert isinstance(cron, str)
    zone = timezone.strip() if isinstance(timezone, str) and timezone.strip() else None
    jitter = coerce_jitter_seconds(jitter_seconds)
    return describe_cron(cron.strip(), zone, jitter), runs


def scheduled_step_summary(role: str, params: dict[str, object] | None) -> str | None:
    """The plain-English summary a scheduled trigger step carries on its
    response: ``describe_cron`` of its ``cron`` in its
    ``timezone``. ``None`` for any other step, for a schedule with no cron, and
    for an ``interval_seconds`` schedule: that wins over ``cron`` exactly as in
    the scheduler, and the card keeps its "every N" text for it. Pure: no
    database, no clock."""
    try:
        return _scheduled_step_summary(role, params)
    except Exception:  # a response field must never fail the response
        return None


def _scheduled_step_summary(role: str, params: dict[str, object] | None) -> str | None:
    if role != "trigger" or not params:
        return None
    interval = params.get("interval_seconds")
    if interval not in (None, ""):
        return None
    cron = params.get("cron")
    if not isinstance(cron, str) or not cron.strip():
        return None
    zone = params.get("timezone")
    return describe_cron(
        cron.strip(),
        zone.strip() if isinstance(zone, str) and zone.strip() else None,
        coerce_jitter_seconds(params.get("jitter_seconds")),
    )
