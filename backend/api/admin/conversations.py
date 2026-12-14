"""Admin conversation metadata endpoint (thinned to a pure REST adapter).

METADATA ONLY: admins cannot read message content — the service function
(``backend.services.conversations.admin_user_conversations_summary``) selects
counts and timestamps off ``conversations`` and touches no encrypted column,
and this router imports only the metadata-only summary function from the
conversations service — no decrypting name is bound in this module.
"""

from uuid import UUID

from fastapi import APIRouter

from backend.api.admin.deps import AdminUser
from backend.schemas.conversations import AdminUserConversationsSummary
from backend.services.conversations import (
    admin_user_conversations_summary as _admin_user_conversations_summary_service,
)

router = APIRouter(prefix="/api/admin/conversations", tags=["admin-conversations"])


@router.get("/users/{user_id}/summary", response_model=AdminUserConversationsSummary)
async def admin_user_conversations_summary(
    user_id: UUID,
    admin: AdminUser,
) -> AdminUserConversationsSummary:
    """Aggregate metadata only — admins cannot read message content."""
    return await _admin_user_conversations_summary_service(user_id)
