"""Admin Tenant Config endpoints (thinned to a pure REST
adapter, mirroring ``backend/api/admin/llm_models.py`` / ``rbac.py``).

Every handler here is a thin wrapper: parse the request, call the shared
service layer (``backend.services.tenant_config``), translate any raised
``backend.services.errors.ServiceError`` into this transport's HTTP status
code, and return. All business logic — the ``public_url``/``frontend_url``
scheme + production validation, the OIDC discovery check, and the
``audit_admin_actions`` write — lives in the service, so the REST path and
the Admin Control MCP tools (``backend/admin_agent/tools/
tenant_config.py`` / ``tenant_config_write.py``) produce identical rows
regardless of entry path. The tool surface deliberately exposes a NARROWER
input schema than this endpoint (see ``tenant_config_write.py``'s module
docstring) — OIDC/deployment fields stay REST-only.

Endpoint function names are preserved exactly from the pre-refactor inline
version (they double as FastAPI's default ``operationId``, which the
TypeScript codegen pipeline depends on) — do not rename them.

``PATCH /api/admin/tenant/auth-sources`` is a SEPARATE
endpoint from ``PATCH /api/admin/tenant/config`` above, deliberately not a
field on ``TenantConfigPatch`` — see
``backend.services.tenant_config.set_auth_sources``'s docstring for why.
"""

from fastapi import APIRouter, HTTPException, status

from backend.api.admin.deps import AdminActor
from backend.schemas.tenant import AuthSourcesPatch, TenantConfigAdminResponse, TenantConfigPatch
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.tenant_config import get_tenant_config as _get_tenant_config_service
from backend.services.tenant_config import set_auth_sources as _set_auth_sources_service
from backend.services.tenant_config import (
    update_tenant_config as _update_tenant_config_service,
)

router = APIRouter(prefix="/api/admin/tenant", tags=["admin-tenant"])


@router.get("/config", response_model=TenantConfigAdminResponse)
async def get_tenant_config(
    admin: AdminActor,
):
    try:
        return await _get_tenant_config_service()
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.patch("/config", response_model=TenantConfigAdminResponse)
async def patch_tenant_config(
    body: TenantConfigPatch,
    admin: AdminActor,
):
    try:
        return await _update_tenant_config_service(admin, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ConflictError as exc:
        # update_tenant_config now also refuses (409) an OIDC-field change
        # that would leave no admin able to sign in — see that service
        # function's own docstring.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.patch("/auth-sources", response_model=TenantConfigAdminResponse)
async def patch_auth_sources(
    body: AuthSourcesPatch,
    admin: AdminActor,
):
    """Change which login method(s) this tenant accepts.

    A dedicated endpoint, not a ``TenantConfigPatch`` field — see
    ``backend.services.tenant_config.set_auth_sources``'s docstring for the
    lockout guard rails (409) this always runs.
    """
    try:
        return await _set_auth_sources_service(admin, body.auth_sources)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
