"""Admin built-in tools endpoints — a pure REST adapter over
``backend.services.builtin_tools``.

``/api/admin/tools/built-in``: the Built-in tab's data. The server is the
one ``kind='builtin'`` row (its id is in the response): enable/disable use the
generic ``/api/admin/tools/mcp-servers/{id}/enable|disable`` and persona
attachment the unchanged persona routes. The server and its tools cannot be
created, edited or deleted.

Status codes: 404 an unknown tool or one with no settings; 422 settings that
do not validate (unknown key, out of range).
"""

from fastapi import APIRouter, HTTPException, status

from backend.api.admin.deps import AdminActor
from backend.schemas.builtin_tools import BuiltinToolSettingsUpdate, BuiltinToolsResponse
from backend.services.builtin_tools import list_builtin_tools as _list_service
from backend.services.builtin_tools import update_builtin_tool_settings as _update_service
from backend.services.errors import NotFoundError, ValidationError

router = APIRouter(prefix="/api/admin/tools/built-in", tags=["admin-builtin-tools"])


@router.get("", response_model=BuiltinToolsResponse)
async def list_builtin_tools(admin: AdminActor) -> BuiltinToolsResponse:
    return await _list_service()


@router.put("/{tool}/settings", response_model=BuiltinToolsResponse)
async def update_builtin_tool_settings(
    tool: str, body: BuiltinToolSettingsUpdate, admin: AdminActor
) -> BuiltinToolsResponse:
    try:
        return await _update_service(admin, tool, body.settings)
    except NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
