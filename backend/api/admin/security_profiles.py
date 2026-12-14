"""Admin security-profile endpoints — a pure REST
adapter over ``backend.services.security_profiles``, shared with the Admin
Control tools ``list_security_profiles`` / ``create_security_profile`` /
``update_security_profile`` / ``delete_security_profile``.

Per-user assignment and the users-list warnings live under
``/api/admin/users/{id}`` (``backend/api/admin/users.py``).
"""

from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from backend.api.admin.deps import AdminActor
from backend.schemas.security_profiles import (
    SecurityProfileCreate,
    SecurityProfileListItem,
    SecurityProfileResponse,
    SecurityProfileUpdate,
)
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.security_profiles import (
    create_security_profile as _create_service,
)
from backend.services.security_profiles import (
    delete_security_profile as _delete_service,
)
from backend.services.security_profiles import get_security_profile as _get_service
from backend.services.security_profiles import (
    list_security_profiles as _list_service,
)
from backend.services.security_profiles import (
    update_security_profile as _update_service,
)

router = APIRouter(prefix="/api/admin/security-profiles", tags=["admin-security-profiles"])


@router.get("", response_model=list[SecurityProfileListItem])
async def list_security_profiles(admin: AdminActor) -> list[SecurityProfileListItem]:
    return await _list_service()


@router.post("", response_model=SecurityProfileResponse, status_code=status.HTTP_201_CREATED)
async def create_security_profile(
    body: SecurityProfileCreate, admin: AdminActor
) -> SecurityProfileResponse:
    try:
        return await _create_service(admin, body)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/{profile_id}", response_model=SecurityProfileResponse)
async def get_security_profile(profile_id: UUID, admin: AdminActor) -> SecurityProfileResponse:
    """One profile with its lists, user count and drift ``warnings``
    (computed from the servers' current manifests)."""
    try:
        return await _get_service(profile_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.patch("/{profile_id}", response_model=SecurityProfileResponse)
async def update_security_profile(
    profile_id: UUID, body: SecurityProfileUpdate, admin: AdminActor
) -> SecurityProfileResponse:
    try:
        return await _update_service(admin, profile_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.delete("/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_security_profile(profile_id: UUID, admin: AdminActor) -> None:
    """Delete a profile; its users are left with no profile."""
    try:
        await _delete_service(admin, profile_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
