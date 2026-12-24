"""``GET /api/dashboard`` - one read behind the employee chat's Dashboard.

The conversations listing is per user already, but the paused turns' cards and
the automation runs across every automation would need one request each; this
is the one small read for them. Ownership-scoped like every other
``/api/conversations`` and ``/api/automations`` read. Approve / Decline and Stop
are NOT here: they go over the chat socket exactly as in the conversation.
"""

from __future__ import annotations

from fastapi import APIRouter

from backend.api.conversations import CallerId, CallerUsageVisibility
from backend.schemas.dashboard import DashboardOut
from backend.services import dashboard as svc
from backend.services.usage_boxes import NO_USAGE

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


@router.get("", response_model=DashboardOut)
async def get_dashboard(
    user_id: CallerId, visibility: CallerUsageVisibility = NO_USAGE
) -> DashboardOut:
    conversations, truncated = await svc.dashboard_conversations(user_id)
    running, recent = await svc.dashboard_runs(user_id, show_tokens=visibility.tokens)
    return DashboardOut(
        conversations=conversations,
        truncated=truncated,
        running_runs=running,
        recent_runs=recent,
    )
