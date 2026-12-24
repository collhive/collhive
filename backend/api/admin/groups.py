"""Admin group endpoints - a pure REST adapter over
``backend.services.groups``, which the Admin Control tools share.

A group is a named set of users an admin assigns access to: persona connections, a security
profile (ordered by precedence among the groups'), DEBUG, Show usage and "members are admins".
Effective access is computed live from a user's direct assignments plus every group they are
in; see ``backend/services/effective_access.py``. Errors: 404 unknown group/user/persona/
profile, 409 a taken name or a change that would leave no active admin able to sign in, 422
bad input (blank name, the dev-bypass seed user as a member, an order that is not every group
once).

Route ordering: the literal ``/precedence`` is declared before ``/{group_id}`` routes.
"""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status

from backend.api.admin.deps import AdminActor
from backend.constants import (
    GROUP_MEMBER_CANDIDATES_DEFAULT_LIMIT,
    GROUP_MEMBER_CANDIDATES_MAX_LIMIT,
)
from backend.schemas.detail_level import DetailLevelRequest
from backend.schemas.groups import (
    AdminGroupAdminFlagRequest,
    AdminGroupCreateRequest,
    AdminGroupDebugRequest,
    AdminGroupDeletePreview,
    AdminGroupListItem,
    AdminGroupMembersRequest,
    AdminGroupMembersResult,
    AdminGroupPersonasRequest,
    AdminGroupPersonasResult,
    AdminGroupPrecedenceRequest,
    AdminGroupRenameRequest,
    AdminGroupResponse,
    AdminGroupSecurityProfileRequest,
    AdminGroupUsageVisibilityRequest,
    MemberCandidate,
)
from backend.services import groups as svc
from backend.services.errors import ConflictError, NotFoundError, ValidationError

router = APIRouter(prefix="/api/admin/groups", tags=["admin-groups"])


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, ConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, ValidationError):
        return HTTPException(status_code=exc.status_code, detail=exc.http_detail)
    raise exc


@router.get("", response_model=list[AdminGroupListItem])
async def list_groups(admin: AdminActor) -> list[AdminGroupListItem]:
    """Every group in precedence order, with member and persona counts."""
    return await svc.list_groups()


@router.post("", response_model=AdminGroupResponse, status_code=status.HTTP_201_CREATED)
async def create_group(body: AdminGroupCreateRequest, admin: AdminActor) -> AdminGroupResponse:
    """Create an empty group (display name only; unique ignoring letter case, 409 on a clash)."""
    try:
        return await svc.create_group(admin, body.name)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc


@router.put("/precedence", response_model=list[AdminGroupListItem])
async def reorder_groups(
    body: AdminGroupPrecedenceRequest, admin: AdminActor
) -> list[AdminGroupListItem]:
    """Set the security-profile precedence: every group id exactly once, highest first."""
    try:
        return await svc.reorder_groups(admin, body.group_ids)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc


@router.get("/{group_id}", response_model=AdminGroupResponse)
async def get_group(group_id: UUID, admin: AdminActor) -> AdminGroupResponse:
    try:
        return await svc.get_group(group_id)
    except NotFoundError as exc:
        raise _http(exc) from exc


@router.patch("/{group_id}", response_model=AdminGroupResponse)
async def rename_group(
    group_id: UUID, body: AdminGroupRenameRequest, admin: AdminActor
) -> AdminGroupResponse:
    try:
        return await svc.rename_group(admin, group_id, body.name)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc


@router.get("/{group_id}/delete-preview", response_model=AdminGroupDeletePreview)
async def delete_preview(group_id: UUID, admin: AdminActor) -> AdminGroupDeletePreview:
    """What deleting the group would take away from its members (for the confirm), and
    whether it would be refused for leaving no active admin. Writes nothing."""
    try:
        return await svc.delete_preview(admin, group_id)
    except NotFoundError as exc:
        raise _http(exc) from exc


@router.delete("/{group_id}", response_model=AdminGroupDeletePreview)
async def delete_group(group_id: UUID, admin: AdminActor) -> AdminGroupDeletePreview:
    """Delete the group (allowed with members). Returns what it took away; 409 when it
    would leave no active admin able to sign in."""
    try:
        return await svc.delete_group(admin, group_id)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc


# --- members ---------------------------------------------------------------


@router.get("/{group_id}/member-candidates", response_model=list[MemberCandidate])
async def member_candidates(
    group_id: UUID,
    admin: AdminActor,
    search: str | None = None,
    limit: int = Query(
        GROUP_MEMBER_CANDIDATES_DEFAULT_LIMIT, ge=1, le=GROUP_MEMBER_CANDIDATES_MAX_LIMIT
    ),
) -> list[MemberCandidate]:
    """Users who can be added: not already members; never the dev-bypass seed user."""
    try:
        return await svc.member_candidates(group_id, search=search, limit=limit)
    except NotFoundError as exc:
        raise _http(exc) from exc


@router.post("/{group_id}/members", response_model=AdminGroupMembersResult)
async def add_members(
    group_id: UUID, body: AdminGroupMembersRequest, admin: AdminActor
) -> AdminGroupMembersResult:
    """Add one or many users (idempotent). 422 for the dev-bypass seed user."""
    try:
        return await svc.add_members(admin, group_id, body.user_ids)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc


@router.post("/{group_id}/members/remove", response_model=AdminGroupMembersResult)
async def remove_members(
    group_id: UUID, body: AdminGroupMembersRequest, admin: AdminActor
) -> AdminGroupMembersResult:
    """Remove one or many users; ids that are not members are skipped. 409 when it would
    leave no active admin able to sign in."""
    try:
        return await svc.remove_members(admin, group_id, body.user_ids)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc


@router.delete("/{group_id}/members/{user_id}", response_model=AdminGroupMembersResult)
async def remove_member(
    group_id: UUID, user_id: UUID, admin: AdminActor
) -> AdminGroupMembersResult:
    """Remove one user; 404 when they are not a member."""
    try:
        return await svc.remove_members(admin, group_id, [user_id], strict=True)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc


# --- personas --------------------------------------------------------------


@router.post("/{group_id}/personas", response_model=AdminGroupPersonasResult)
async def add_personas(
    group_id: UUID, body: AdminGroupPersonasRequest, admin: AdminActor
) -> AdminGroupPersonasResult:
    """Connect the group's members to one or many personas (idempotent)."""
    try:
        return await svc.add_personas(admin, group_id, body.persona_ids)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc


@router.post("/{group_id}/personas/remove", response_model=AdminGroupPersonasResult)
async def remove_personas(
    group_id: UUID, body: AdminGroupPersonasRequest, admin: AdminActor
) -> AdminGroupPersonasResult:
    try:
        return await svc.remove_personas(admin, group_id, body.persona_ids)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc


@router.delete("/{group_id}/personas/{persona_id}", response_model=AdminGroupPersonasResult)
async def remove_persona(
    group_id: UUID, persona_id: UUID, admin: AdminActor
) -> AdminGroupPersonasResult:
    """Disconnect one persona; 404 when it is not connected."""
    try:
        return await svc.remove_personas(admin, group_id, [persona_id], strict=True)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc


# --- settings --------------------------------------------------------------


@router.put("/{group_id}/security-profile", response_model=AdminGroupResponse)
async def set_security_profile(
    group_id: UUID, body: AdminGroupSecurityProfileRequest, admin: AdminActor
) -> AdminGroupResponse:
    """Set the group's security profile (``null`` clears it)."""
    try:
        return await svc.set_security_profile(admin, group_id, body.security_profile_id)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc


@router.patch("/{group_id}/debug", response_model=AdminGroupResponse)
async def set_debug(
    group_id: UUID, body: AdminGroupDebugRequest, admin: AdminActor
) -> AdminGroupResponse:
    try:
        return await svc.set_debug_enabled(admin, group_id, body.debug_enabled)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc


@router.patch("/{group_id}/usage-visibility", response_model=AdminGroupResponse)
async def set_usage_boxes(
    group_id: UUID, body: AdminGroupUsageVisibilityRequest, admin: AdminActor
) -> AdminGroupResponse:
    try:
        return await svc.set_usage_boxes(admin, group_id, body)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc


@router.patch("/{group_id}/detail-level", response_model=AdminGroupResponse)
async def set_detail_level(
    group_id: UUID, body: DetailLevelRequest, admin: AdminActor
) -> AdminGroupResponse:
    """Set or clear (``null``) how technical members' answers read: ``plain``, ``balanced``
    or ``technical``. A member's own level wins; otherwise the level of their
    highest-precedence group that has one."""
    try:
        return await svc.set_detail_level(admin, group_id, body.detail_level)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc


@router.patch("/{group_id}/admin-flag", response_model=AdminGroupResponse)
async def set_members_are_admins(
    group_id: UUID, body: AdminGroupAdminFlagRequest, admin: AdminActor
) -> AdminGroupResponse:
    """Mark or unmark "members are admins"; unmarking is refused (409) when it would leave
    no active admin able to sign in."""
    try:
        return await svc.set_members_are_admins(admin, group_id, body.members_are_admins)
    except (NotFoundError, ConflictError, ValidationError) as exc:
        raise _http(exc) from exc
