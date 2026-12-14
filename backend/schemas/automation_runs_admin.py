"""Pydantic schemas for the admin-wide automation-runs summary
(the "no admin-wide source" follow-up, per a
2026-09-15 decision).

Backs ``GET /api/admin/automations/runs/summary`` — counts of
``automation_runs`` rows by ``AutomationRunStatus``, over two fixed time
windows ("today" and "the last 7 days"), across EVERY owner. Deliberately
no per-run payload (no ``instance_id``, no ``error`` text, no
``token_usage``): this is
a dashboard aggregate, not a listing; a per-run detail view stays
user-scoped (``GET /api/automations/{id}/runs``, unchanged).

Every existing ``automation_runs`` endpoint is scoped to the calling
user's own automation/instance (see ``backend/services/automations.py::
list_automation_runs``) — this is the first ADMIN-WIDE read over the
table, which is exactly why it needed its own endpoint rather than a
widened existing one.

Serialised to OpenAPI / TypeScript via the codegen pipeline: never
hand-edit ``packages/types/generated/`` — change these Pydantic models
instead.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class AutomationRunsStatusCounts(BaseModel):
    """Counts of ``automation_runs`` rows by ``AutomationRunStatus``, over
    one time window. ``total`` is the sum of every status field below,
    computed server-side (not a Pydantic computed field) so the frontend
    never has to recompute it from a per-status breakdown it may not even
    render — see ``AutomationRunStatus`` (``backend/db/constants.py``) for
    what each status field means.

    ``failed``:
    the sum of every status that means the run did NOT succeed and is NOT
    still in-progress or paused waiting on the user — ``error``,
    ``rbac_denied``, ``policy_blocked``, ``autonomy_denied``. Before this
    field existed, the admin Overview's "Failed runs" metric read
    ``today.error`` alone, silently undercounting a run that failed for
    any OTHER reason (a role losing a grant mid-run, a policy block, an
    autonomy-tier denial) — three of the four ways a run can actually
    fail. ``running``/``success``/``clarification``/``paused_reconsent``
    are deliberately excluded: none of those describes a failure.
    """

    total: int = Field(..., description="Sum of every status count below.")
    failed: int = Field(
        ...,
        description=(
            "error + rbac_denied + policy_blocked + autonomy_denied — every status "
            "that means the run did NOT succeed and is NOT still running or paused."
        ),
    )
    running: int = 0
    success: int = 0
    error: int = 0
    rbac_denied: int = 0
    policy_blocked: int = 0
    autonomy_denied: int = 0
    clarification: int = 0
    paused_reconsent: int = 0


class AutomationRunsSummary(BaseModel):
    """Response for ``GET /api/admin/automations/runs/summary``.

    ``today`` — runs whose ``started_at`` falls within the current UTC
    calendar day (``date_trunc('day', now())`` onward — matches the
    "Runs today" framing, a calendar-day count, not a rolling
    24 hours).
    ``last_7_days`` — runs whose ``started_at`` is within the last 7*24
    hours (a rolling window, not 7 calendar days) — a SUPERSET of
    ``today``, computed independently rather than derived from it, so a
    future caller reading `last_7_days` alone never has to reason about
    whether "today" is or isn't already folded in.
    """

    today: AutomationRunsStatusCounts
    last_7_days: AutomationRunsStatusCounts
