"""Admin definition endpoints - a pure REST adapter over
``backend.services.definitions``, the one owner of import and export.

A **definition** is an importable workspace or service: a zip of ``definition.yaml``,
a service's entry file and an optional README (a workspace may also be a bare
``definition.yaml``). Admin only.

- ``POST /api/admin/tools/definitions/preview`` (multipart ``file``) writes nothing and
  returns what the definition is and needs; it runs the validators a create runs.
- ``POST /api/admin/tools/definitions/import`` (multipart ``file`` and an optional
  ``display_name``) creates the record disabled (a service also unpublished) and
  returns 201 ``{kind, server_id}``.
- ``GET /api/admin/tools/environments/{id}/export`` and
  ``GET /api/admin/tools/services/{id}/export`` download the zip. Query:
  ``definition_id``, ``version`` and, for a service, ``revision_id``.

Status codes: 404 not found; 409 an import whose display name is taken (the body is
``{code: "display_name_taken", message}``, the UI asks for another name); 422 a
refused file, definition or export query, whose ``detail`` is the structured
``DefinitionRefusal`` (``{code, field, message}``, ``field`` a path into the
definition such as ``tools[0].argv_template``).
"""

from typing import Literal
from uuid import UUID

from fastapi import (
    APIRouter,
    HTTPException,
    Request,
    Response,
    status,
)

from backend.api.admin.deps import AdminActor
from backend.api.admin.uploads import read_upload
from backend.constants import DEFINITION_UPLOAD_MAX_BYTES
from backend.schemas.definition_sources import (
    DEFINITION_SOURCE_REFUSAL_RESPONSES,
    CatalogPick,
    CatalogResponse,
    CatalogUse,
    DefinitionSettingsRequest,
    DefinitionSettingsResponse,
    DefinitionUpdatePreview,
    DefinitionUpdateRequest,
    DefinitionUpdateResponse,
)
from backend.schemas.definitions import (
    DEFINITION_REFUSAL_RESPONSES,
    DefinitionImportResponse,
    DefinitionPreviewResponse,
)
from backend.services import definition_record_updates as updates_service
from backend.services import definition_sources as sources_service
from backend.services import definitions as definitions_service
from backend.services.errors import ConflictError, NotFoundError, ValidationError

router = APIRouter(prefix="/api/admin/tools", tags=["admin-definitions"])


#: Declared in OpenAPI only (the routes read the raw request, see ``_read_upload``), so the
#: generated client keeps its multipart body.
_UPLOAD_BODY = {
    "required": True,
    "content": {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["file"],
                "properties": {
                    "file": {"type": "string", "format": "binary"},
                    "display_name": {"type": "string"},
                    # The runner the record is created on (default: the
                    # default runner). A size the definition asks for above its maximum is refused.
                    "runner_id": {"type": "string", "format": "uuid"},
                },
            }
        }
    },
}


async def _read_upload(request: Request) -> tuple[bytes, str | None, UUID | None]:
    """The uploaded file's bytes, the optional ``display_name`` and the optional ``runner_id``
    (bounded before any parsing, see ``backend.api.admin.uploads``)."""
    upload = await read_upload(
        request,
        max_file_bytes=DEFINITION_UPLOAD_MAX_BYTES,
        too_large=f"The file is larger than {DEFINITION_UPLOAD_MAX_BYTES} bytes.",
    )
    raw_runner = (upload.fields.get("runner_id") or "").strip()
    try:
        runner_id = UUID(raw_runner) if raw_runner else None
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "runner_not_found",
                "field": "runner_id",
                "message": "That sandbox runner does not exist.",
            },
        ) from None
    return upload.data, upload.fields.get("display_name"), runner_id


@router.get(
    "/definitions/catalog",
    response_model=CatalogResponse,
    responses=DEFINITION_SOURCE_REFUSAL_RESPONSES,
)
async def definition_catalog(
    admin: AdminActor, kind: Literal["workspace", "service"] | None = None, refresh: bool = False
) -> CatalogResponse:
    """The definitions the enabled sources offer, for one kind or both. A source never fetched or
    last fetched more than 15 minutes ago is refreshed first; ``refresh=true`` refreshes every
    enabled source. Only versions this CollHive can run are offered."""
    return await sources_service.get_catalog(kind, refresh)


@router.post(
    "/definitions/catalog/preview",
    response_model=DefinitionPreviewResponse,
    responses=DEFINITION_SOURCE_REFUSAL_RESPONSES,
)
async def preview_catalog_definition(
    pick: CatalogPick, admin: AdminActor
) -> DefinitionPreviewResponse:
    """Download the listed files of one version, verify their size and sha256, and preview them
    exactly as an uploaded file is previewed. Writes nothing."""
    try:
        return await sources_service.preview_pick(pick)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.post(
    "/definitions/catalog/use",
    response_model=DefinitionImportResponse,
    status_code=status.HTTP_201_CREATED,
    responses=DEFINITION_SOURCE_REFUSAL_RESPONSES,
)
async def use_catalog_definition(use: CatalogUse, admin: AdminActor) -> DefinitionImportResponse:
    """Import one version of a catalogue definition: the record is created disabled (a service
    also unpublished) with the source as provenance."""
    try:
        return await sources_service.use_pick(admin, use)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "display_name_taken", "message": str(exc)},
        ) from exc


def _updated(call):
    """Run a record-update call, mapping the service errors to their HTTP answers."""

    async def run():
        try:
            return await call
        except NotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except ValidationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc

    return run()


@router.get(
    "/services/{service_id}/update-preview",
    response_model=DefinitionUpdatePreview,
    responses=DEFINITION_SOURCE_REFUSAL_RESPONSES,
)
async def preview_service_update(
    service_id: UUID, admin: AdminActor, version: str | None = None
) -> DefinitionUpdatePreview:
    """What updating the service to a newer version of its definition would change: the code diff,
    the package differences and the live-setting differences. Writes nothing."""
    return await _updated(updates_service.preview_update("service", service_id, version))


@router.post(
    "/services/{service_id}/update",
    response_model=DefinitionUpdateResponse,
    responses=DEFINITION_SOURCE_REFUSAL_RESPONSES,
)
async def update_service_from_definition(
    service_id: UUID, body: DefinitionUpdateRequest, admin: AdminActor
) -> DefinitionUpdateResponse:
    """Save the newer version's code and packages as a new unpublished revision. The live
    settings that differ are returned, not applied."""
    return await _updated(updates_service.apply_service_update(admin, service_id, body.version))


@router.post(
    "/services/{service_id}/update/settings",
    response_model=DefinitionSettingsResponse,
    responses=DEFINITION_SOURCE_REFUSAL_RESPONSES,
)
async def apply_service_update_settings(
    service_id: UUID, body: DefinitionSettingsRequest, admin: AdminActor
) -> DefinitionSettingsResponse:
    """Apply the named live-setting differences of a definition version, each on its own."""
    return await _updated(
        updates_service.apply_service_settings(admin, service_id, body.version, body.fields)
    )


@router.get(
    "/environments/{environment_id}/update-preview",
    response_model=DefinitionUpdatePreview,
    responses=DEFINITION_SOURCE_REFUSAL_RESPONSES,
)
async def preview_environment_update(
    environment_id: UUID, admin: AdminActor, version: str | None = None
) -> DefinitionUpdatePreview:
    """What updating the workspace to a newer version of its definition would change. Writes
    nothing."""
    return await _updated(updates_service.preview_update("workspace", environment_id, version))


@router.post(
    "/environments/{environment_id}/update",
    response_model=DefinitionUpdateResponse,
    responses=DEFINITION_SOURCE_REFUSAL_RESPONSES,
)
async def update_environment_from_definition(
    environment_id: UUID, body: DefinitionUpdateRequest, admin: AdminActor
) -> DefinitionUpdateResponse:
    """Apply the newer version of the definition as one audited PATCH."""
    return await _updated(
        updates_service.apply_workspace_update(admin, environment_id, body.version)
    )


def _zip(exported: definitions_service.ExportedDefinition) -> Response:
    return Response(
        content=exported.content,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{exported.filename}"'},
    )


@router.post(
    "/definitions/preview",
    response_model=DefinitionPreviewResponse,
    responses=DEFINITION_REFUSAL_RESPONSES,
    openapi_extra={"requestBody": _UPLOAD_BODY},
)
async def preview_definition(admin: AdminActor, request: Request) -> DefinitionPreviewResponse:
    data, _, _ = await _read_upload(request)
    try:
        return await definitions_service.preview_definition(data)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.post(
    "/definitions/import",
    response_model=DefinitionImportResponse,
    status_code=status.HTTP_201_CREATED,
    responses=DEFINITION_REFUSAL_RESPONSES,
    openapi_extra={"requestBody": _UPLOAD_BODY},
)
async def import_definition(admin: AdminActor, request: Request) -> DefinitionImportResponse:
    data, display_name, runner_id = await _read_upload(request)
    try:
        return await definitions_service.import_definition(
            admin, data, display_name, runner_id=runner_id
        )
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "display_name_taken", "message": str(exc)},
        ) from exc


@router.get(
    "/environments/{environment_id}/export",
    response_class=Response,
    responses={**DEFINITION_REFUSAL_RESPONSES, 200: {"content": {"application/zip": {}}}},
)
async def export_environment(
    environment_id: UUID,
    admin: AdminActor,
    definition_id: str | None = None,
    version: str | None = None,
) -> Response:
    try:
        return _zip(
            await definitions_service.export_environment(
                environment_id, definition_id=definition_id, version=version
            )
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.get(
    "/services/{service_id}/export",
    response_class=Response,
    responses={**DEFINITION_REFUSAL_RESPONSES, 200: {"content": {"application/zip": {}}}},
)
async def export_service(
    service_id: UUID,
    admin: AdminActor,
    definition_id: str | None = None,
    version: str | None = None,
    revision_id: UUID | None = None,
) -> Response:
    try:
        return _zip(
            await definitions_service.export_service(
                service_id, definition_id=definition_id, version=version, revision_id=revision_id
            )
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
