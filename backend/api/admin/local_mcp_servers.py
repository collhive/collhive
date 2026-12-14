"""Admin CRUD for local MCP servers (thinned to a pure REST
adapter, mirroring ``backend/api/admin/mcp_servers.py``).

Every handler here is a thin wrapper: parse the request, call the shared
service layer (``backend.services.local_mcp_servers``), translate any raised
``backend.services.errors.ServiceError`` into this transport's HTTP status
code, and return. All business logic — the dual-table create (``mcp_servers``
+ ``local_mcp_servers`` in one transaction), name-uniqueness, the
``declared_manifest`` -> parent ``capability_manifest`` sync + mutating-skill
backfill, the skill-reference delete guard, and the ``audit_admin_actions``
write — lives in the service, so the REST path and the Admin Control MCP
tools (``backend/admin_agent/tools/local_mcp_servers.py`` /
``local_mcp_servers_write.py``) produce identical rows regardless of entry
path.

Endpoint function names are preserved exactly from the pre-refactor
inline-CRUD version (they double as FastAPI's default ``operationId``, which
the TypeScript codegen pipeline depends on) — do not rename them.

Each local server has a linked ``mcp_servers`` row (kind='local') plus a
``local_mcp_servers`` sidecar row holding the launch config (command/args/env)
and the admin-declared tool manifest. Local servers have no ``base_url`` —
the Electron relay spawns them on the employee's machine.

Native MCP servers (``backend/api/admin/mcp_servers.py``) and API wrappers
(``backend/api/admin/api_wrappers.py``) are separate slices — untouched here.
"""

from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from backend.api.admin.deps import AdminActor
from backend.schemas.local_mcp_servers import (
    LocalMcpServerCreate,
    LocalMcpServerPatch,
    LocalMcpServerResponse,
)
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.local_mcp_servers import (
    create_local_mcp_server as _create_local_mcp_server_service,
)
from backend.services.local_mcp_servers import (
    delete_local_mcp_server as _delete_local_mcp_server_service,
)
from backend.services.local_mcp_servers import (
    get_local_mcp_server as _get_local_mcp_server_service,
)
from backend.services.local_mcp_servers import (
    list_local_mcp_servers as _list_local_mcp_servers_service,
)
from backend.services.local_mcp_servers import (
    promote_discovered_manifest as _promote_discovered_manifest_service,
)
from backend.services.local_mcp_servers import (
    update_local_mcp_server as _update_local_mcp_server_service,
)

router = APIRouter(prefix="/api/admin/tools/local-mcp-servers", tags=["admin-local-mcp-servers"])


@router.get("", response_model=list[LocalMcpServerResponse])
async def list_local_mcp_servers(
    admin: AdminActor,
) -> list[LocalMcpServerResponse]:
    return await _list_local_mcp_servers_service()


@router.get("/{local_server_id}", response_model=LocalMcpServerResponse)
async def get_local_mcp_server(
    local_server_id: UUID,
    admin: AdminActor,
) -> LocalMcpServerResponse:
    try:
        return await _get_local_mcp_server_service(local_server_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("", response_model=LocalMcpServerResponse, status_code=status.HTTP_201_CREATED)
async def create_local_mcp_server(
    body: LocalMcpServerCreate,
    admin: AdminActor,
) -> LocalMcpServerResponse:
    try:
        return await _create_local_mcp_server_service(admin, body)
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.patch("/{local_server_id}", response_model=LocalMcpServerResponse)
async def patch_local_mcp_server(
    local_server_id: UUID,
    body: LocalMcpServerPatch,
    admin: AdminActor,
) -> LocalMcpServerResponse:
    try:
        return await _update_local_mcp_server_service(admin, local_server_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.delete("/{local_server_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_local_mcp_server(
    local_server_id: UUID,
    admin: AdminActor,
) -> None:
    try:
        await _delete_local_mcp_server_service(admin, local_server_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post(
    "/{local_server_id}/promote-discovered",
    response_model=LocalMcpServerResponse,
)
async def promote_discovered_manifest(
    local_server_id: UUID,
    admin: AdminActor,
) -> LocalMcpServerResponse:
    """Promote the relay-discovered manifest to the authoritative declared_manifest.

    Returns 404 if the server does not exist or has no discovered_manifest yet.
    """
    try:
        return await _promote_discovered_manifest_service(admin, local_server_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
