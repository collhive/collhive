"""Admin CRUD for LLM models (thinned to a pure REST adapter,
mirroring ``backend/api/admin/skills.py`` / ``rbac.py``).

Every handler here is a thin wrapper: parse the request, call the shared
service layer (``backend.services.llm_models``), translate any raised
``backend.services.errors.ServiceError`` into this transport's HTTP status
code, and return. All business logic — the provider/model lookups, the
``_check_model_delete_blockers`` guard, and the ``audit_admin_actions``
write — lives in the service, so the REST path and the Admin Control MCP
tools (``backend/admin_agent/tools/llm_models.py`` /
``llm_models_write.py``) produce identical rows regardless of entry path.

Endpoint function names are preserved exactly from the pre-refactor
inline-CRUD version (they double as FastAPI's default ``operationId``, which
the TypeScript codegen pipeline depends on) — do not rename them.

Provider CRUD (including the ``api_key`` secret paths) lives in
``backend/api/admin/providers.py`` over ``backend/services/providers.py``
 — separate from this models-only module.
"""

from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from backend.api.admin.deps import AdminActor
from backend.llm_discovery.schemas import (
    ModelRefreshApplyRequest,
    ModelRefreshPreview,
    ModelRefreshPreviewRequest,
    ModelRefreshResult,
)
from backend.schemas.llm_models import (
    MODEL_REFUSAL_RESPONSES,
    ModelCreate,
    ModelPatch,
    ModelResponse,
)
from backend.schemas.model_chains import ModelDeleteChainImpact
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.llm_models import create_model as _create_model_service
from backend.services.llm_models import delete_model as _delete_model_service
from backend.services.llm_models import disable_model as _disable_model_service
from backend.services.llm_models import enable_model as _enable_model_service
from backend.services.llm_models import get_model as _get_model_service
from backend.services.llm_models import list_models as _list_models_service
from backend.services.llm_models import model_delete_impact as _model_delete_impact_service
from backend.services.llm_models import update_model as _update_model_service
from backend.services.model_refresh import apply_refresh as _apply_refresh_service
from backend.services.model_refresh import preview_refresh as _preview_refresh_service

router = APIRouter(prefix="/api/admin/providers", tags=["admin-models"])


@router.get("/{provider_id}/models", response_model=list[ModelResponse])
async def list_models(
    provider_id: UUID,
    admin: AdminActor,
):
    try:
        return await _list_models_service(provider_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/{provider_id}/models",
    response_model=ModelResponse,
    status_code=status.HTTP_201_CREATED,
    responses=MODEL_REFUSAL_RESPONSES,
)
async def create_model(
    provider_id: UUID,
    body: ModelCreate,
    admin: AdminActor,
):
    try:
        return await _create_model_service(admin, provider_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.post("/{provider_id}/models/refresh-preview", response_model=ModelRefreshPreview)
async def preview_models_refresh(
    provider_id: UUID,
    body: ModelRefreshPreviewRequest,
    admin: AdminActor,
) -> ModelRefreshPreview:
    """What the provider reports for the saved models (omit
    ``model_ids`` for all of them) against what is saved. Writes nothing."""
    try:
        return await _preview_refresh_service(provider_id, body.model_ids)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.post("/{provider_id}/models/refresh", response_model=ModelRefreshResult)
async def apply_models_refresh(
    provider_id: UUID,
    body: ModelRefreshApplyRequest,
    admin: AdminActor,
) -> ModelRefreshResult:
    """Write the fields the admin ticked in the preview."""
    try:
        return await _apply_refresh_service(admin, provider_id, body.models)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.get("/{provider_id}/models/{model_id}", response_model=ModelResponse)
async def get_model(
    provider_id: UUID,
    model_id: UUID,
    admin: AdminActor,
):
    try:
        return await _get_model_service(provider_id, model_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.patch(
    "/{provider_id}/models/{model_id}",
    response_model=ModelResponse,
    responses=MODEL_REFUSAL_RESPONSES,
)
async def patch_model(
    provider_id: UUID,
    model_id: UUID,
    body: ModelPatch,
    admin: AdminActor,
):
    try:
        return await _update_model_service(admin, provider_id, model_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.post("/{provider_id}/models/{model_id}/enable", response_model=ModelResponse)
async def enable_model(
    provider_id: UUID,
    model_id: UUID,
    admin: AdminActor,
):
    try:
        return await _enable_model_service(admin, provider_id, model_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{provider_id}/models/{model_id}/disable", response_model=ModelResponse)
async def disable_model(
    provider_id: UUID,
    model_id: UUID,
    admin: AdminActor,
):
    try:
        return await _disable_model_service(admin, provider_id, model_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/{provider_id}/models/{model_id}/delete-impact", response_model=ModelDeleteChainImpact)
async def model_delete_impact(
    provider_id: UUID,
    model_id: UUID,
    admin: AdminActor,
) -> ModelDeleteChainImpact:
    """Dry run: the model chains deleting this model would take
    it out of, and which it would leave empty. Read by the remove confirm
    before it asks; changes nothing."""
    try:
        return await _model_delete_impact_service(provider_id, model_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete("/{provider_id}/models/{model_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_model(
    provider_id: UUID,
    model_id: UUID,
    admin: AdminActor,
):
    try:
        await _delete_model_service(admin, provider_id, model_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        detail = exc.detail if exc.detail is not None else str(exc)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail) from exc
