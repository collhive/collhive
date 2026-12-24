"""Admin user endpoints (thinned to a pure REST adapter, mirroring ``backend/api/admin/skills.py``).

``GET /api/admin/users/stale`` stays read-only, backed by
``backend.services.users`` (unchanged). The six CRUD/lifecycle operations
below are the admin Users page — backed by
``backend.services.admin_users``, the shared service layer the Admin
Control tools (``backend/admin_agent/tools/users.py`` / ``users_write.py``)
also call, so both entry paths produce identical rows.

Route ordering note: ``GET /stale`` and ``GET ""`` (list) must both exist
under the same ``/api/admin/users`` prefix with no path-parameter overlap —
FastAPI matches literal path segments before ``{user_id}``, so this is safe
regardless of declaration order, but ``{user_id}``-scoped routes are kept
below the two collection-level routes for readability.
"""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status

from backend.api.admin.deps import AdminActor
from backend.constants import LIST_USERS_DEFAULT_LIMIT, LIST_USERS_MAX_LIMIT
from backend.schemas.detail_level import DetailLevelRequest
from backend.schemas.personas import UserPersonaConnection
from backend.schemas.security_profiles import UserProfileWarning, UserSecurityProfileRequest
from backend.schemas.tool_ask_grants import ToolAskGrantOut
from backend.schemas.users import (
    SetupLinkResult,
    SortOrderLiteral,
    StaleClientResponse,
    UserAdminResponse,
    UserChangeRoleRequest,
    UserCreateRequest,
    UserCreateResult,
    UserDebugRequest,
    UserListResponse,
    UserListSortLiteral,
    UserRoleLiteral,
    UserUsageVisibilityRequest,
)
from backend.services import tool_ask_grants as _grants_service
from backend.services.admin_users import change_role as _change_role_service
from backend.services.admin_users import create_user as _create_user_service
from backend.services.admin_users import deactivate_user as _deactivate_user_service
from backend.services.admin_users import delete_user as _delete_user_service
from backend.services.admin_users import get_user as _get_user_service
from backend.services.admin_users import list_users as _list_users_service
from backend.services.admin_users import reactivate_user as _reactivate_user_service
from backend.services.admin_users import reset_credential as _reset_credential_service
from backend.services.admin_users import set_debug_enabled as _set_debug_enabled_service
from backend.services.admin_users import set_detail_level as _set_detail_level_service
from backend.services.admin_users import set_usage_boxes as _set_usage_visibility_service
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.security_profiles import (
    list_user_profile_warnings as _list_user_profile_warnings_service,
)
from backend.services.security_profiles import (
    set_user_security_profile as _set_user_security_profile_service,
)
from backend.services.user_personas import connect_user_persona as _connect_user_persona_service
from backend.services.user_personas import (
    disconnect_user_persona as _disconnect_user_persona_service,
)
from backend.services.user_personas import list_user_personas as _list_user_personas_service
from backend.services.users import list_stale_clients as _list_stale_clients_service

router = APIRouter(prefix="/api/admin/users", tags=["admin-users"])


@router.get("/stale", response_model=list[StaleClientResponse])
async def list_stale_clients(
    admin: AdminActor,
) -> list[StaleClientResponse]:
    """Return users who have not been seen since min_app_version was last raised."""
    return await _list_stale_clients_service()


@router.get("", response_model=UserListResponse)
async def list_users(
    admin: AdminActor,
    search: str | None = None,
    auth_source: str | None = None,
    role: UserRoleLiteral | None = None,
    active: bool | None = None,
    limit: int = Query(LIST_USERS_DEFAULT_LIMIT, ge=1, le=LIST_USERS_MAX_LIMIT),
    offset: int = Query(0, ge=0),
    sort: UserListSortLiteral = "name",
    order: SortOrderLiteral = "asc",
) -> UserListResponse:
    """List/search users. Every filter is optional and ANDed.

    ``sort`` (``name`` | ``month_tokens`` | ``month_cost``) and ``order``
    order the whole filtered list, by this calendar month's tokens
    or estimated cost for the two month sorts; every row carries the month's
    figures either way.

    ``limit``/``offset`` page the result; FastAPI's
    ``Query`` bounds validation is a fast-fail 422 for an out-of-range
    ``limit`` — the service layer clamps too, so the same bound holds for
    the tool entry path, which has no FastAPI-level validation.
    """
    return await _list_users_service(
        search=search,
        auth_source=auth_source,
        role=role,
        active=active,
        limit=limit,
        offset=offset,
        sort=sort,
        order=order,
    )


@router.get("/{user_id}", response_model=UserAdminResponse)
async def get_user(
    user_id: UUID,
    admin: AdminActor,
) -> UserAdminResponse:
    """Fetch a single user by id — the
    admin Users page's pinned-row fetch after create, so the one-time
    setup link's reveal band always has a row to attach to regardless of
    where pagination would otherwise put the new row (list_users sorts by
    display_name/email, not creation order)."""
    try:
        return await _get_user_service(user_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("", response_model=UserCreateResult, status_code=status.HTTP_201_CREATED)
async def create_user(
    body: UserCreateRequest,
    admin: AdminActor,
) -> UserCreateResult:
    try:
        return await _create_user_service(admin, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{user_id}/reset-credential", response_model=SetupLinkResult)
async def reset_user_credential(
    user_id: UUID,
    admin: AdminActor,
) -> SetupLinkResult:
    try:
        return await _reset_credential_service(admin, user_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{user_id}/deactivate", response_model=UserAdminResponse)
async def deactivate_user(
    user_id: UUID,
    admin: AdminActor,
) -> UserAdminResponse:
    try:
        return await _deactivate_user_service(admin, user_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{user_id}/reactivate", response_model=UserAdminResponse)
async def reactivate_user(
    user_id: UUID,
    admin: AdminActor,
) -> UserAdminResponse:
    try:
        return await _reactivate_user_service(admin, user_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.patch("/{user_id}/role", response_model=UserAdminResponse)
async def change_user_role(
    user_id: UUID,
    body: UserChangeRoleRequest,
    admin: AdminActor,
) -> UserAdminResponse:
    try:
        return await _change_role_service(admin, user_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.patch("/{user_id}/debug", response_model=UserAdminResponse)
async def set_user_debug(
    user_id: UUID,
    body: UserDebugRequest,
    admin: AdminActor,
) -> UserAdminResponse:
    """Grant or revoke a user's debug access — the raw model
    requests and responses of their own turns. Shared with the
    ``set_user_debug`` tool; an admin may set it on their own account."""
    try:
        return await _set_debug_enabled_service(admin, user_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.patch("/{user_id}/usage-visibility", response_model=UserAdminResponse)
async def set_user_usage_visibility(
    user_id: UUID,
    body: UserUsageVisibilityRequest,
    admin: AdminActor,
) -> UserAdminResponse:
    """Set what the user is shown of the model names, tokens and estimated cost
    of their own answers: the three boxes ``model``,
    ``tokens`` and ``cost``, any combination. Shared with the
    ``set_user_usage_visibility`` tool; an admin may set it on their own
    account. A DEBUG user sees all three regardless."""
    try:
        return await _set_usage_visibility_service(admin, user_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.patch("/{user_id}/detail-level", response_model=UserAdminResponse)
async def set_user_detail_level(
    user_id: UUID,
    body: DetailLevelRequest,
    admin: AdminActor,
) -> UserAdminResponse:
    """Set or clear (``null``) how technical the user's answers read: ``plain``, ``balanced``
    or ``technical``. The user's own level wins over their groups'; an admin may set it on
    their own account."""
    try:
        return await _set_detail_level_service(admin, user_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    user_id: UUID,
    admin: AdminActor,
) -> None:
    try:
        await _delete_user_service(admin, user_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# User <-> persona connections — backed by
# ``backend.services.user_personas``, shared with the tools
# ``list_user_personas`` / ``connect_user_persona`` / ``disconnect_user_persona``.
# 409 for the dev-bypass seed user while DEV_AUTH_BYPASS is off.
# ---------------------------------------------------------------------------


@router.get("/{user_id}/personas", response_model=list[UserPersonaConnection])
async def list_user_personas(
    user_id: UUID,
    admin: AdminActor,
) -> list[UserPersonaConnection]:
    try:
        return await _list_user_personas_service(user_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{user_id}/personas/{persona_id}", response_model=UserPersonaConnection)
async def connect_user_persona(
    user_id: UUID,
    persona_id: UUID,
    admin: AdminActor,
) -> UserPersonaConnection:
    """Connect a user to a persona. Idempotent — re-connecting returns the
    existing connection (200 either way, mirroring attach-skill)."""
    try:
        return await _connect_user_persona_service(admin, user_id, persona_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.delete("/{user_id}/personas/{persona_id}", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect_user_persona(
    user_id: UUID,
    persona_id: UUID,
    admin: AdminActor,
) -> None:
    try:
        await _disconnect_user_persona_service(admin, user_id, persona_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Security profile — backed by
# ``backend.services.security_profiles``, shared with the tool
# ``set_user_security_profile``. 409 for the hidden dev-bypass seed user.
# ---------------------------------------------------------------------------


@router.put("/{user_id}/security-profile", response_model=UserAdminResponse)
async def set_user_security_profile(
    user_id: UUID,
    body: UserSecurityProfileRequest,
    admin: AdminActor,
) -> UserAdminResponse:
    """Assign a security profile to a user (``null`` removes it). Admins are
    assignable like anyone — a profile narrows their own chat, tool calls
    and automations, never the admin portal."""
    try:
        await _set_user_security_profile_service(admin, user_id, body.security_profile_id)
        return await _get_user_service(user_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/{user_id}/profile-warnings", response_model=list[UserProfileWarning])
async def list_user_profile_warnings(
    user_id: UUID,
    admin: AdminActor,
) -> list[UserProfileWarning]:
    """The warnings behind the users list's ``profile_warnings`` count: the
    user's profile allows only listed servers and the list is empty, or it
    has a tool deny entry that no longer resolves."""
    try:
        return await _list_user_profile_warnings_service(user_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/{user_id}/tool-ask-grants", response_model=list[ToolAskGrantOut])
async def list_user_tool_ask_grants(user_id: UUID, admin: AdminActor) -> list[ToolAskGrantOut]:
    """The tools this user chose "Approve and don't ask again" for."""
    try:
        return await _grants_service.list_user_grants(user_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete("/{user_id}/tool-ask-grants/{grant_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_user_tool_ask_grant(user_id: UUID, grant_id: UUID, admin: AdminActor) -> None:
    """Revoke one of this user's grants (audited in ``audit_admin_actions`` and as a
    ``tool_ask_revoked`` trace row, source ``admin``). 404 for an unknown user or a
    grant that is not theirs."""
    try:
        await _grants_service.admin_revoke_grant(admin, user_id, grant_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
