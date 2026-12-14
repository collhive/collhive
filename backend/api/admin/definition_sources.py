"""Admin definition-source endpoints - a pure REST adapter over
``backend.services.definition_sources``, the one owner of sources, their token and the cached
catalogue. Admin only.

- ``GET / POST /api/admin/system/definition-sources`` list and add a source;
  ``PATCH / DELETE .../{id}`` rename, re-address, enable / disable, delete.
- ``PUT / DELETE .../{id}/token`` set and clear the bearer token. **Write-only**: no response
  carries it, only ``has_token``; the request body is never logged.
- ``GET .../{id}/definitions`` the source's cached definitions (never fetches).
- ``POST .../{id}/refresh`` fetches the source's ``index.json`` now (the only other fetch is the
  catalogue route's, for a stale copy). A failed fetch is recorded on the source (``fetch_error``)
  and returned, not raised.

Status codes: 404 unknown source; 409 a taken name (``{code: "display_name_taken", message}``);
422 a refusal, whose ``detail`` is the structured ``DefinitionSourceRefusal``.
"""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Response, status

from backend.api.admin.deps import AdminActor
from backend.schemas.definition_sources import (
    DEFINITION_SOURCE_REFUSAL_RESPONSES,
    DefinitionSourceCreate,
    DefinitionSourcePatch,
    DefinitionSourceResponse,
    DefinitionSourceTokenSet,
    SourceDefinitionsResponse,
)
from backend.services import definition_sources as sources
from backend.services.errors import ConflictError, NotFoundError, ValidationError

router = APIRouter(prefix="/api/admin/system/definition-sources", tags=["admin-definition-sources"])


def _taken(exc: ConflictError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": "display_name_taken", "message": str(exc)},
    )


@router.get("", response_model=list[DefinitionSourceResponse])
async def list_sources(admin: AdminActor) -> list[DefinitionSourceResponse]:
    return await sources.list_sources()


@router.post(
    "",
    response_model=DefinitionSourceResponse,
    status_code=status.HTTP_201_CREATED,
    responses=DEFINITION_SOURCE_REFUSAL_RESPONSES,
)
async def create_source(
    body: DefinitionSourceCreate, admin: AdminActor
) -> DefinitionSourceResponse:
    try:
        return await sources.create_source(admin, body)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise _taken(exc) from exc


@router.patch(
    "/{source_id}",
    response_model=DefinitionSourceResponse,
    responses=DEFINITION_SOURCE_REFUSAL_RESPONSES,
)
async def update_source(
    source_id: UUID, body: DefinitionSourcePatch, admin: AdminActor
) -> DefinitionSourceResponse:
    try:
        return await sources.update_source(admin, source_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise _taken(exc) from exc


@router.delete("/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_source(source_id: UUID, admin: AdminActor) -> Response:
    try:
        await sources.delete_source(admin, source_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put(
    "/{source_id}/token",
    response_model=DefinitionSourceResponse,
    responses=DEFINITION_SOURCE_REFUSAL_RESPONSES,
)
async def set_source_token(
    source_id: UUID, body: DefinitionSourceTokenSet, admin: AdminActor
) -> DefinitionSourceResponse:
    """Set or replace the bearer token. Write-only: it is stored encrypted and never returned."""
    try:
        return await sources.set_token(admin, source_id, body.token.get_secret_value())
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.delete("/{source_id}/token", response_model=DefinitionSourceResponse)
async def clear_source_token(source_id: UUID, admin: AdminActor) -> DefinitionSourceResponse:
    try:
        return await sources.clear_token(admin, source_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/{source_id}/definitions", response_model=SourceDefinitionsResponse)
async def source_definitions(source_id: UUID, admin: AdminActor) -> SourceDefinitionsResponse:
    """What the source offered at its last fetch, enabled or not. Reads the cache: it never
    contacts the source (only Refresh does)."""
    try:
        return await sources.get_source_definitions(source_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{source_id}/refresh", response_model=DefinitionSourceResponse)
async def refresh_source(source_id: UUID, admin: AdminActor) -> DefinitionSourceResponse:
    """Fetch the source's catalogue now. The answer says how it went (`fetch_error`)."""
    try:
        return await sources.refresh_source(source_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
