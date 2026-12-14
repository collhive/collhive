from fastapi import APIRouter, HTTPException, status

from backend.constants import DEFAULT_DEV_AUTH_BYPASS, ENV_DEV_AUTH_BYPASS, env_bool
from backend.schemas.tenant import TenantConfigResponse
from backend.services.errors import NotFoundError
from backend.services.tenant_config import get_public_tenant_config

router = APIRouter(prefix="/api/tenant", tags=["tenant"])


@router.get("/config", response_model=TenantConfigResponse)
async def get_tenant_config():
    try:
        response = await get_public_tenant_config()
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    dev_auth_enabled = env_bool(ENV_DEV_AUTH_BYPASS, DEFAULT_DEV_AUTH_BYPASS)
    return response.model_copy(update={"dev_auth_enabled": dev_auth_enabled})
