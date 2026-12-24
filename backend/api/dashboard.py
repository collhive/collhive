"""``GET /api/dashboard`` - one read behind the employee chat's Dashboard.

The conversations listing is per user already, but the paused turn's card and
the automation runs across every automation would need one request each; this
is the one small read for them. Ownership-scoped like every other
``/api/conversations`` and ``/api/automations`` read. Approve / Decline and Stop
are NOT here: they go over the chat socket exactly as in the conversation.
"""

from __future__ import annotations

from fastapi import APIRouter

from backend.api.conversations import CallerId, CallerUsageVisibility, _active_confirm
from backend.db.constants import ConversationActivity
from backend.schemas.dashboard import DashboardConversation, DashboardOut, DashboardPause
from backend.services import dashboard as svc
from backend.services.paused_turns import read_paused_turn
from backend.services.usage_boxes import NO_USAGE

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])

# A paused turn's card is read from the database; bound how many are read.
_MAX_PAUSES = 20


@router.get("", response_model=DashboardOut)
async def get_dashboard(
    user_id: CallerId,
    visibility: CallerUsageVisibility = NO_USAGE,
) -> DashboardOut:
    summaries = await svc.dashboard_conversations(user_id)
    rows: list[DashboardConversation] = []
    reads = 0
    for summary in summaries:
        pause = None
        if summary.activity == ConversationActivity.NEEDS_INPUT and reads < _MAX_PAUSES:
            reads += 1
            paused = await read_paused_turn(user_id, summary.id)
            if paused is not None:
                info = paused.pause
                pause = DashboardPause(
                    reason=paused.reason.value,
                    turn_id=info.turn_id if info is not None else None,
                    confirm=_active_confirm(paused),
                )
        rows.append(DashboardConversation(conversation=summary, pause=pause))
    running, recent = await svc.dashboard_runs(user_id, show_tokens=visibility.tokens)
    return DashboardOut(conversations=rows, running_runs=running, recent_runs=recent)
