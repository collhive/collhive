"""Admin System Config endpoints (thinned to a pure REST
adapter, mirroring ``backend/api/admin/llm_models.py`` / ``rbac.py``).

Every handler here is a thin wrapper: parse the request, call the shared
service layer (``backend.services.system_config``), translate any raised
``backend.services.errors.ServiceError`` into this transport's HTTP status
code, and return. All business logic — the model-list validation and
the ``audit_admin_actions`` write — lives in the service, so the REST path
and the Admin Control MCP tools (``backend/admin_agent/tools/
system_config.py`` / ``system_config_write.py``) produce identical rows
regardless of entry path.

Endpoint function names are preserved exactly from the pre-refactor inline
version (they double as FastAPI's default ``operationId``, which the
TypeScript codegen pipeline depends on) — do not rename them.
"""

from fastapi import APIRouter, HTTPException, status

from backend.api.admin.deps import AdminActor
from backend.constants import LOCAL_MCP_SERVERS_PARKED
from backend.schemas.admin_features import AdminFeatures
from backend.schemas.model_settings import MODEL_SETTING_REFUSAL_RESPONSES
from backend.schemas.release_info import VersionInfo
from backend.schemas.system_config import SystemConfigPatch, SystemConfigResponse
from backend.services.errors import NotFoundError, ValidationError
from backend.services.release_info import get_version_info
from backend.services.system_config import get_system_config as _get_system_config_service
from backend.services.system_config import (
    update_system_config as _update_system_config_service,
)

router = APIRouter(prefix="/api/admin/system", tags=["admin-system"])


@router.get("/config", response_model=SystemConfigResponse)
async def get_system_config(
    admin: AdminActor,
):
    try:
        return await _get_system_config_service()
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.patch(
    "/config", response_model=SystemConfigResponse, responses=MODEL_SETTING_REFUSAL_RESPONSES
)
async def patch_system_config(
    body: SystemConfigPatch,
    admin: AdminActor,
):
    try:
        return await _update_system_config_service(admin, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.get("/version", response_model=VersionInfo)
async def get_collhive_version(admin: AdminActor) -> VersionInfo:
    """The running build. Admin only: nothing outside needs it."""
    return get_version_info()


@router.get("/features", response_model=AdminFeatures)
async def get_admin_features(admin: AdminActor) -> AdminFeatures:
    """Which optional parts this build offers, so Studio shows only those."""
    return AdminFeatures(local_mcp_servers=not LOCAL_MCP_SERVERS_PARKED)
