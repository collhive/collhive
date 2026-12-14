"""Admin audit stats query endpoint (thinned to a pure REST adapter).

Provides a single safe, configurable analytics endpoint over ``audit_tool_calls``:

    POST /api/admin/audit/stats/query

Every metric, dimension, filter field and operator maps to a fixed server-side
SQLAlchemy expression taken from an allowlist registry — the SAFETY CORE, which lives (moved
verbatim) in ``backend/services/audit.py``.  No raw or interpolated SQL is ever constructed —
values are always bound parameters.  This mirrors the closed-set routing-enum discipline used for
supervisor/subagent skill selection.  The closed-set request/response schemas
moved by name to ``backend/schemas/audit_stats.py``.

Source table: ``audit_tool_calls`` ONLY.  No other audit tables are touched.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException

from backend.api.admin.deps import AdminUser
from backend.schemas.audit_stats import StatsQuery, StatsResult
from backend.services.audit import query_audit_stats as _query_audit_stats_service
from backend.services.errors import ValidationError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/audit/stats", tags=["admin-audit-stats"])


@router.post("/query", response_model=StatsResult)
async def query_audit_stats(
    body: StatsQuery,
    admin: AdminUser,
) -> StatsResult:
    """Execute a safe, allowlist-driven aggregate query over ``audit_tool_calls``.

    Every metric, dimension, filter field, and operator maps to a fixed
    server-side SQLAlchemy expression.  No raw SQL is ever constructed.

    Caps:
    - Time range must be ≤ ``STATS_MAX_TIME_RANGE_DAYS`` (90) days.
    - Result set is capped at ``STATS_MAX_ROWS`` (10 000) rows; queries that
      would exceed this limit receive a 400.
    """
    try:
        return await _query_audit_stats_service(body)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
