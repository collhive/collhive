"""Admin CRUD for LLM providers (thinned to a pure REST adapter,
mirroring ``backend/api/admin/llm_models.py`` / ``mcp_servers.py``).

Every handler here is a thin wrapper: parse the request, call the shared
service layer (``backend.services.providers``), translate any raised
``backend.services.errors.ServiceError`` into this transport's HTTP status
code, and return. All business logic — the credential encrypt-on-create /
rotate-key writes, the canonical-model auto-seed, the
``_check_delete_blockers`` guard, the ``clear_model_cache()`` invalidation,
and the ``audit_admin_actions`` writes — lives in the service.

Endpoint function names are preserved exactly from the pre-refactor
inline-CRUD version (they double as FastAPI's default ``operationId``, which
the TypeScript codegen pipeline depends on) — do not rename them. The
request/response schemas moved verbatim to ``backend/schemas/providers.py``.

``test_provider`` (``POST /{provider_id}/test``, a live connectivity probe)
stays INLINE here — it's a diagnostic action, not CRUD, mirroring
``mcp_servers.py``'s ``test_mcp_server``; it reads the provider through the
service and never touches the DB itself.
"""

import time
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, status

from backend.api.admin.deps import AdminActor
from backend.llm_discovery.schemas import DiscoveredModel, DiscoveryResult, ModelLimitsRequest
from backend.schemas.model_chains import ModelDeleteChainImpact
from backend.schemas.providers import (
    ProviderCreate,
    ProviderKindInfo,
    ProviderPatch,
    ProviderResponse,
    ProviderRotateKey,
    ProviderTestResult,
)
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.providers import create_provider as _create_provider_service
from backend.services.providers import delete_provider as _delete_provider_service
from backend.services.providers import disable_provider as _disable_provider_service
from backend.services.providers import (
    discover_one_model_limits as _discover_one_model_limits_service,
)
from backend.services.providers import (
    discover_provider_models as _discover_provider_models_service,
)
from backend.services.providers import enable_provider as _enable_provider_service
from backend.services.providers import get_provider as _get_provider_service
from backend.services.providers import list_provider_kinds as _list_provider_kinds_service
from backend.services.providers import list_providers as _list_providers_service
from backend.services.providers import (
    provider_delete_impact as _provider_delete_impact_service,
)
from backend.services.providers import rotate_provider_key as _rotate_provider_key_service
from backend.services.providers import update_provider as _update_provider_service

router = APIRouter(prefix="/api/admin/providers", tags=["admin-providers"])


@router.get("", response_model=list[ProviderResponse])
async def list_providers(
    admin: AdminActor,
):
    return await _list_providers_service()


# Declared before "/{provider_id}" so "kinds" never parses as a provider id.
@router.get("/kinds", response_model=list[ProviderKindInfo])
async def list_provider_kinds(
    admin: AdminActor,
):
    """Every provider kind: label, SDK default Base URL and the
    rules the admin's Base URL / Org ID / discovery fields follow."""
    return _list_provider_kinds_service()


@router.get("/{provider_id}", response_model=ProviderResponse)
async def get_provider(
    provider_id: UUID,
    admin: AdminActor,
):
    try:
        return await _get_provider_service(provider_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("", response_model=ProviderResponse, status_code=status.HTTP_201_CREATED)
async def create_provider(
    body: ProviderCreate,
    admin: AdminActor,
):
    try:
        return await _create_provider_service(admin, body)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.patch("/{provider_id}", response_model=ProviderResponse)
async def patch_provider(
    provider_id: UUID,
    body: ProviderPatch,
    admin: AdminActor,
):
    try:
        return await _update_provider_service(admin, provider_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{provider_id}/rotate-key", response_model=ProviderResponse)
async def rotate_provider_key(
    provider_id: UUID,
    body: ProviderRotateKey,
    admin: AdminActor,
):
    try:
        return await _rotate_provider_key_service(admin, provider_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{provider_id}/enable", response_model=ProviderResponse)
async def enable_provider(
    provider_id: UUID,
    admin: AdminActor,
):
    try:
        return await _enable_provider_service(admin, provider_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{provider_id}/disable", response_model=ProviderResponse)
async def disable_provider(
    provider_id: UUID,
    admin: AdminActor,
):
    try:
        return await _disable_provider_service(admin, provider_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{provider_id}/test", response_model=ProviderTestResult)
async def test_provider(
    provider_id: UUID,
    admin: AdminActor,
):
    try:
        provider = await _get_provider_service(provider_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    start = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(provider.base_url)
        latency_ms = int((time.monotonic() - start) * 1000)
        return ProviderTestResult(reachable=resp.status_code < 500, latency_ms=latency_ms)
    except Exception as exc:
        latency_ms = int((time.monotonic() - start) * 1000)
        return ProviderTestResult(reachable=False, latency_ms=latency_ms, error=str(exc))


@router.get("/{provider_id}/delete-impact", response_model=ModelDeleteChainImpact)
async def provider_delete_impact(provider_id: UUID, admin: AdminActor) -> ModelDeleteChainImpact:
    """Dry run: the model chains deleting this provider — with
    all its models — would take members out of, and which it would leave
    empty. Read by the remove confirm before it asks; changes nothing."""
    try:
        return await _provider_delete_impact_service(provider_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete("/{provider_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_provider(
    provider_id: UUID,
    admin: AdminActor,
) -> None:
    try:
        await _delete_provider_service(admin, provider_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        detail = exc.detail if exc.detail is not None else str(exc)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail) from exc


@router.post("/{provider_id}/discover-models", response_model=DiscoveryResult)
async def discover_provider_models(
    provider_id: UUID,
    admin: AdminActor,
):
    try:
        return await _discover_provider_models_service(provider_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{provider_id}/model-limits", response_model=DiscoveredModel)
async def discover_model_limits(
    provider_id: UUID,
    body: ModelLimitsRequest,
    admin: AdminActor,
):
    """The limits one listed model reports, for the Add-model
    form's pre-fill (Ollama: the one ``/api/show`` call, only now)."""
    try:
        return await _discover_one_model_limits_service(provider_id, body.model_identifier)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
