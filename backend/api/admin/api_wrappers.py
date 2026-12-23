"""Admin CRUD for API wrappers.

Each wrapper has a linked mcp_servers row (kind='wrapper').

Thinned to a pure REST adapter (completing the read
slice): every handler parses the request, calls the shared service layer
(``backend.services.api_wrappers``), translates any raised
``backend.services.errors.ServiceError`` into this transport's HTTP status
code, and returns. All business logic — validation, the DB writes, the
admin-AI discovery telemetry (``audit_event_id`` + token-usage
accumulators), and the ``audit_admin_actions`` writes — lives in the
service. The wrapper *builder* surface is still deliberately NOT exposed as
Admin Control tools (scope note); only ``list_wrappers`` /
``get_wrapper`` back the read-only tools.

``import-openapi`` touches no database and stays fully inline;
``refresh-spec`` reads the stored wrapper via the read service and does its
spec fetch + diff here (no DB write).

Endpoint function names are preserved exactly from the pre-refactor version
(they double as FastAPI's default ``operationId``, which the TypeScript
codegen pipeline depends on) — do not rename them.
"""

import logging
from typing import Annotated
from uuid import UUID

import httpx
from fastapi import APIRouter, File, HTTPException, Query, UploadFile, status
from pydantic import BaseModel

from backend.admin_agent.wrapper_discovery import DiscoveredOperation, DiscoveryResult
from backend.api.admin.deps import AdminActor, AdminUser
from backend.api_wrappers.openapi import diff_operations, import_openapi_spec
from backend.schemas.api_wrappers import (
    TestRunRequest,
    TestRunResponse,
    WrapperCreate,
    WrapperPatch,
    WrapperResponse,
)
from backend.services.api_wrappers import create_wrapper as _create_wrapper_service
from backend.services.api_wrappers import delete_wrapper as _delete_wrapper_service
from backend.services.api_wrappers import (
    discover_wrapper_operations as _discover_operations_service,
)
from backend.services.api_wrappers import (
    discover_wrapper_single_operation as _discover_single_op_service,
)
from backend.services.api_wrappers import get_wrapper as _get_wrapper_service
from backend.services.api_wrappers import list_wrappers as _list_wrappers_service
from backend.services.api_wrappers import test_wrapper_operation as _test_operation_service
from backend.services.api_wrappers import update_wrapper as _update_wrapper_service
from backend.services.errors import (
    ConflictError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/tools/api-wrappers", tags=["admin-api-wrappers"])


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("", response_model=list[WrapperResponse])
async def list_wrappers(
    admin: AdminActor,
) -> list[WrapperResponse]:
    return await _list_wrappers_service()


@router.get("/{wrapper_id}", response_model=WrapperResponse)
async def get_wrapper(
    wrapper_id: UUID,
    admin: AdminActor,
) -> WrapperResponse:
    try:
        return await _get_wrapper_service(wrapper_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("", response_model=WrapperResponse, status_code=status.HTTP_201_CREATED)
async def create_wrapper(
    body: WrapperCreate,
    admin: AdminUser,
) -> WrapperResponse:
    try:
        return await _create_wrapper_service(admin, body)
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.patch("/{wrapper_id}", response_model=WrapperResponse)
async def patch_wrapper(
    wrapper_id: UUID,
    body: WrapperPatch,
    admin: AdminUser,
) -> WrapperResponse:
    try:
        return await _update_wrapper_service(admin, wrapper_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.delete("/{wrapper_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_wrapper(
    wrapper_id: UUID,
    admin: AdminUser,
) -> None:
    try:
        await _delete_wrapper_service(admin, wrapper_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{wrapper_id}/operations/{op_name}/test", response_model=TestRunResponse)
async def test_operation(
    wrapper_id: UUID,
    op_name: str,
    body: TestRunRequest,
    admin: AdminUser,
) -> TestRunResponse:
    """Dispatch a single operation via the real wrapper runtime and record the result.

    Uses the acting admin's OAuth token (if the wrapper requires OAuth).
    Returns 412 if the admin is not connected to the wrapper.
    """
    try:
        return await _test_operation_service(admin, wrapper_id, op_name, body.arguments)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PreconditionFailedError as exc:
        raise HTTPException(
            status_code=status.HTTP_412_PRECONDITION_FAILED,
            detail=exc.detail if exc.detail is not None else str(exc),
        ) from exc


class DiscoverRequest(BaseModel):
    transport: str
    source_type: str  # "url" | "cli_help"
    url: str | None = None
    cli_help_output: str | None = None
    follow_links: bool = True


class SingleOpDiscoverRequest(BaseModel):
    operation_name: str
    base_url: str
    transport: str
    api_name: str | None = None
    hint: str | None = None
    url: str | None = None


@router.post("/discover", response_model=DiscoveryResult)
async def discover_operations(
    body: DiscoverRequest,
    admin: AdminUser,
) -> DiscoveryResult:
    """Run AI-assisted operation discovery from a docs URL or CLI help output.

    Returns a list of discovered operations WITHOUT saving. The admin reviews
    and applies them via the normal POST / or PATCH /{id} endpoints.
    """
    try:
        return await _discover_operations_service(
            admin,
            transport=body.transport,
            source_type=body.source_type,
            url=body.url,
            cli_help_output=body.cli_help_output,
            follow_links=body.follow_links,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.post("/discover-operation", response_model=DiscoveredOperation)
async def discover_single_op(
    body: SingleOpDiscoverRequest,
    admin: AdminUser,
) -> DiscoveredOperation:
    """Use the admin agent model to produce a single complete operation definition.

    Standalone — not tied to a saved wrapper id, so it works in both create and
    edit mode. The client supplies the operation name and wrapper context (base
    URL, transport, API display name) from form state.

    Returns 400 if the admin agent model is not configured in system_config.
    """
    try:
        return await _discover_single_op_service(
            admin,
            operation_name=body.operation_name,
            base_url=body.base_url,
            transport=body.transport,
            api_name=body.api_name,
            hint=body.hint,
            url=body.url,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.post("/import-openapi")
async def import_openapi(
    admin: AdminUser,
    spec_url: Annotated[str | None, Query()] = None,
    file: Annotated[UploadFile | None, File()] = None,
) -> dict:
    """Parse an OpenAPI 3.x spec from a URL or uploaded file.

    Returns the parsed base_url + operations list WITHOUT saving — the admin
    reviews the result and submits it via the normal POST / endpoint.
    Exactly one of spec_url or file must be provided.
    """
    if (spec_url is None) == (file is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide exactly one of spec_url or file",
        )

    if spec_url:
        if not spec_url.startswith(("http://", "https://")):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="spec_url must start with http:// or https://",
            )
        try:
            parsed = await import_openapi_spec(spec_url)
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Failed to fetch spec: HTTP {exc.response.status_code}",
            ) from exc
        except (ValueError, httpx.RequestError) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"OpenAPI parse failed: {exc}",
            ) from exc
    else:
        raw = await file.read()  # type: ignore[union-attr]
        try:
            parsed = await import_openapi_spec(raw)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"OpenAPI parse failed: {exc}",
            ) from exc

    return {"base_url": parsed["base_url"], "operations": parsed["operations"]}


@router.post("/{wrapper_id}/refresh-spec")
async def refresh_spec(
    wrapper_id: UUID,
    admin: AdminUser,
) -> dict:
    """Re-fetch the spec from the stored spec_url and return a diff.

    Returns {"added": [...], "removed": [...], "changed": [...]} without
    auto-committing. The admin reviews and applies via PATCH /{wrapper_id}.
    """
    try:
        wrapper = await _get_wrapper_service(wrapper_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    spec_url = (wrapper.base_config or {}).get("spec_url")
    if not spec_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Wrapper has no spec_url stored in base_config",
        )

    try:
        new_parsed = await import_openapi_spec(spec_url)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Failed to fetch spec: HTTP {exc.response.status_code}",
        ) from exc
    except (ValueError, httpx.RequestError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"OpenAPI parse failed: {exc}",
        ) from exc

    return diff_operations(wrapper.operations or [], new_parsed["operations"])
