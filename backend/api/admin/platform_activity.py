"""Platform activity: the live view of database
connections, processes, turns and calls in flight. A thin REST adapter over
``backend.services.platform_activity``; the Admin Assistant's
``get_platform_activity`` tool reads the same function. Read-only, not
audited, no content."""

from fastapi import APIRouter

from backend.api.admin.deps import AdminActor
from backend.schemas.platform_activity import PlatformActivity
from backend.services.platform_activity import platform_activity as _activity_service

router = APIRouter(prefix="/api/admin/platform", tags=["admin-platform-activity"])


@router.get("/activity", response_model=PlatformActivity)
async def get_platform_activity(admin: AdminActor) -> PlatformActivity:
    return await _activity_service()
