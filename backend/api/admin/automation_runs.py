"""Admin-wide automation-runs summary.

Prefix: /api/admin/automations
Auth:   admin users only (``AdminUser`` dep).

One route, thin: parse nothing (no request body/params), call the shared
service layer, return. No ``ServiceError`` can be raised by
``get_automation_runs_summary`` (a pure aggregate read, no ownership/
existence check), so there is nothing to translate — unlike most admin
routes, this file has no try/except at all.
"""

from __future__ import annotations

from fastapi import APIRouter

from backend.api.admin.deps import AdminUser
from backend.schemas.automation_runs_admin import AutomationRunsSummary
from backend.services.automation_runs_admin import get_automation_runs_summary as _get_summary

router = APIRouter(prefix="/api/admin/automations", tags=["admin-automations"])


@router.get("/runs/summary", response_model=AutomationRunsSummary)
async def get_automation_runs_summary(admin: AdminUser) -> AutomationRunsSummary:
    return await _get_summary()
