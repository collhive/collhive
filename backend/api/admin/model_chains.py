"""Admin model-chain endpoints — a pure REST adapter
over ``backend.services.model_chains``, the one owner of chain logic.

A chain is a named, ordered list of models (Admin → Providers → Chains).
Every handler parses the request, calls the service, and translates a raised
``ServiceError`` into this transport's status code: 404 not found, 409 a
taken name or (on delete) a chain still in use — the body is then the
structured ``ModelChainDeleteBlockers`` — and 422 a validation failure.
"""

from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from backend.api.admin.deps import AdminActor
from backend.schemas.model_chains import (
    ModelChainCreate,
    ModelChainDeleteConflict,
    ModelChainMembersSet,
    ModelChainRename,
    ModelChainResponse,
)
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.model_chains import create_model_chain as _create_service
from backend.services.model_chains import delete_model_chain as _delete_service
from backend.services.model_chains import get_model_chain as _get_service
from backend.services.model_chains import list_model_chains as _list_service
from backend.services.model_chains import rename_model_chain as _rename_service
from backend.services.model_chains import set_model_chain_members as _set_members_service

router = APIRouter(prefix="/api/admin/model-chains", tags=["admin-model-chains"])


@router.get("", response_model=list[ModelChainResponse])
async def list_model_chains(admin: AdminActor) -> list[ModelChainResponse]:
    """Every chain, by name, with its members in order; a member whose model
    or provider is disabled carries ``usable: false`` and the reason."""
    return await _list_service()


@router.post("", response_model=ModelChainResponse, status_code=status.HTTP_201_CREATED)
async def create_model_chain(body: ModelChainCreate, admin: AdminActor) -> ModelChainResponse:
    try:
        return await _create_service(admin, body)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/{chain_id}", response_model=ModelChainResponse)
async def get_model_chain(chain_id: UUID, admin: AdminActor) -> ModelChainResponse:
    try:
        return await _get_service(chain_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.patch("/{chain_id}", response_model=ModelChainResponse)
async def rename_model_chain(
    chain_id: UUID, body: ModelChainRename, admin: AdminActor
) -> ModelChainResponse:
    try:
        return await _rename_service(admin, chain_id, body.name)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.put("/{chain_id}/members", response_model=ModelChainResponse)
async def set_model_chain_members(
    chain_id: UUID, body: ModelChainMembersSet, admin: AdminActor
) -> ModelChainResponse:
    """Replace the chain's ordered member list (first tried first)."""
    try:
        return await _set_members_service(admin, chain_id, body.model_ids)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.delete(
    "/{chain_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={409: {"model": ModelChainDeleteConflict, "description": "The chain is in use."}},
)
async def delete_model_chain(chain_id: UUID, admin: AdminActor) -> None:
    try:
        await _delete_service(admin, chain_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        detail = exc.detail if exc.detail is not None else str(exc)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail) from exc
