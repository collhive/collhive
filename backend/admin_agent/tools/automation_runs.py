"""Read-only Admin Control tool over the admin-wide automation-runs summary
(the "parity rule": every admin REST read gets a
matching Admin Control tool).

Mirrors ``backend/admin_agent/tools/automation_blueprints.py`` — calls the
shared service layer (``backend/services/automation_runs_admin.py``)
directly, never reimplements the aggregate itself, and is ``mutating=False``
(the confirm-gate in ``wrapper.run_admin_tool`` is a no-op for it).
"""

from __future__ import annotations

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.automation_runs_admin import AutomationRunsSummary
from backend.services.actor import Actor
from backend.services.automation_runs_admin import (
    get_automation_runs_summary as _get_automation_runs_summary_service,
)


class AutomationRunsSummaryInput(BaseModel):
    """No parameters — the two time windows (today, last 7 days) are fixed."""


@admin_tool(
    name="automation_runs_summary",
    mutating=False,
    input_model=AutomationRunsSummaryInput,
    description=(
        "Get counts of automation runs by status (running/success/error/"
        "rbac_denied/policy_blocked/autonomy_denied/clarification/"
        "paused_reconsent), for today and for the last 7 days, across EVERY "
        "owner — an admin-wide dashboard aggregate, not a per-run listing "
        "(no instance ids, error text, or token usage). Read-only."
    ),
)
async def automation_runs_summary(
    args: AutomationRunsSummaryInput, *, actor: Actor
) -> AutomationRunsSummary:
    return await _get_automation_runs_summary_service()
