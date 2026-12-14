"""Chat runners and the runner queue: what the admin
dashboard's "Chat runners" panel shows. A thin REST adapter over
``backend.services.chat_runners``; the Admin Assistant's
``get_chat_runners`` tool reads the same function."""

from fastapi import APIRouter

from backend.api.admin.deps import AdminActor
from backend.schemas.chat_runners import ChatRunnersOverview
from backend.services.chat_runners import get_runners_overview as _overview_service

router = APIRouter(prefix="/api/admin/chat-runners", tags=["admin-chat-runners"])


@router.get("", response_model=ChatRunnersOverview)
async def get_chat_runners(admin: AdminActor) -> ChatRunnersOverview:
    return await _overview_service()
