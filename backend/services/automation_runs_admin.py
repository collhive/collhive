"""Service layer for the admin-wide automation-runs summary.

The FIRST admin-wide read over ``automation_runs`` — every existing
``automation_runs`` endpoint (``GET /api/automations/{id}/runs``,
``backend/services/automations.py::list_automation_runs``) is scoped to
the calling user's own instance. This is a dashboard aggregate (counts by
status, two fixed time windows, no per-run payload — see
``backend/schemas/automation_runs_admin.py``'s module docstring), called
by both the REST handler (``backend/api/admin/automation_runs.py``) and
the read-only Admin Control tool (``backend/admin_agent/tools/
automation_runs.py``) — mirrors every other admin service's convention.

HTTP-agnostic: raises nothing (a pure read with no ownership/existence
check to fail), returns the typed response directly.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa

from backend.db.constants import AutomationRunStatus
from backend.db.models.automations import AutomationRun
from backend.schemas.automation_runs_admin import AutomationRunsStatusCounts, AutomationRunsSummary
from backend.services._session import session

# Every AutomationRunStatus value, as the exact keyword-argument name
# AutomationRunsStatusCounts uses for it (the StrEnum's own `.value` is
# already the snake_case field name — see that model's field list).
_STATUS_FIELDS: tuple[str, ...] = tuple(s.value for s in AutomationRunStatus)

# The statuses a "failed run" actually means:
# every status that means the run did NOT succeed and is NOT still
# in-progress or paused waiting on the user. Kept as its own FIXED tuple
# (not derived from AutomationRunStatus by exclusion) so adding it stays
# a conscious, per-status decision rather than an automatic default in
# either direction.
_FAILURE_STATUSES: tuple[str, ...] = (
    AutomationRunStatus.ERROR.value,
    AutomationRunStatus.RBAC_DENIED.value,
    AutomationRunStatus.POLICY_BLOCKED.value,
    AutomationRunStatus.AUTONOMY_DENIED.value,
)

# Guards the failure mode a status drifting out of sync produces: a status
# missing from the counts model is silently dropped, not a KeyError.
# `AutomationRunsStatusCounts(**fields)` below passes every
# `_STATUS_FIELDS` entry as a keyword argument, and Pydantic v2 models
# default to `extra="ignore"` — an unrecognized kwarg is silently
# DROPPED, not rejected. Without this assertion, adding a new
# `AutomationRunStatus` member without also adding it as a field on
# `AutomationRunsStatusCounts` would silently vanish that status's count
# from every response — `total` would still be numerically correct (it
# sums `fields.values()`, computed before the Pydantic call), but the
# per-status breakdown, and therefore any manual reasoning about
# `failed` too, would quietly lose that status forever. Runs at import
# time (module load), not on first call, so a schema/enum drift fails
# fast at backend startup/test-collection rather than showing up as a
# support ticket about a metric that doesn't add up.
_SCHEMA_STATUS_FIELDS = frozenset(AutomationRunsStatusCounts.model_fields) - {"total", "failed"}
assert frozenset(_STATUS_FIELDS) == _SCHEMA_STATUS_FIELDS, (
    "AutomationRunStatus and AutomationRunsStatusCounts's per-status fields have "
    f"drifted apart: enum-only={frozenset(_STATUS_FIELDS) - _SCHEMA_STATUS_FIELDS}, "
    f"schema-only={_SCHEMA_STATUS_FIELDS - frozenset(_STATUS_FIELDS)}. Add the "
    "missing field(s) to AutomationRunsStatusCounts (backend/schemas/"
    "automation_runs_admin.py) and decide whether each belongs in "
    "_FAILURE_STATUSES above, then re-run — Pydantic silently drops an "
    "unrecognized kwarg by default, which is exactly the silent-undercount bug "
    "this assertion exists to catch at import time instead."
)


def _zero_filled_counts(counts: dict[str, int]) -> AutomationRunsStatusCounts:
    """Builds the typed, zero-filled response from a {status: count} dict
    — shared by both time windows below."""
    fields = {field: counts.get(field, 0) for field in _STATUS_FIELDS}
    failed = sum(fields[status] for status in _FAILURE_STATUSES)
    return AutomationRunsStatusCounts(total=sum(fields.values()), failed=failed, **fields)


async def get_automation_runs_summary() -> AutomationRunsSummary:
    """Counts of ``automation_runs`` rows by status, for today (the current
    UTC calendar day) and the last 7 days (a rolling window), across every
    owner — no admin RBAC scoping needed beyond the route's own `AdminUser`
    dependency, and no payload beyond the counts themselves.

    ``today`` is a calendar-day boundary (midnight UTC onward), matching
    the "Runs today" framing — NOT a rolling 24 hours.
    ``last_7_days`` is a rolling 7*24-hour window, computed independently
    of ``today`` (a superset, not derived from it).

    ONE query (was two sequential `GROUP BY`
    queries, each its own full-table-filtered scan): `last_7_days_start`
    is always <= `today_start` (today is a subset of the last 7 days), so
    filtering the query's own WHERE by the WIDER window and using a
    Postgres `count(*) FILTER (WHERE ...)` for the NARROWER "today" count
    gets both counts, per status, in a single `GROUP BY` — same technique
    already used by `automation_blueprints_admin.py::_instance_counts`
    for `enabled_instance_count`.
    """
    now = datetime.now(UTC)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    last_7_days_start = now - timedelta(days=7)
    async with session() as db:
        result = await db.execute(
            sa.select(
                AutomationRun.status,
                sa.func.count(),
                sa.func.count().filter(AutomationRun.started_at >= today_start),
            )
            .where(AutomationRun.started_at >= last_7_days_start)
            .group_by(AutomationRun.status)
        )
        rows = result.all()
    last_7_days_counts = {status: count_7d for status, count_7d, _count_today in rows}
    today_counts = {status: count_today for status, _count_7d, count_today in rows}
    return AutomationRunsSummary(
        today=_zero_filled_counts(today_counts),
        last_7_days=_zero_filled_counts(last_7_days_counts),
    )
