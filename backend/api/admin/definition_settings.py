"""Admin endpoints for a workspace's or a service's settings - a pure REST adapter over
``backend.services.definition_settings``.

``GET /api/admin/tools/{environments|services}/{id}/settings`` returns the declaration with each
value and state; ``PATCH`` sets ordinary values (null resets one to its default) and dismisses
the notices of an update's resets; ``PUT`` / ``DELETE .../settings/secrets/{name}`` set (write-only)
and clear a secret setting - for both kinds alike. 404 for an unknown record, 422 for a refused
value (a structured ``{code, field, message}`` naming the setting and its limit). A secret value is
in no response.
"""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from backend.api.admin.deps import AdminActor
from backend.schemas.definition_settings import (
    SettingSecretBody,
    SettingSecretStatus,
    SettingsPatch,
    SettingsResponse,
)
from backend.services import definition_settings
from backend.services.errors import NotFoundError, ValidationError

router = APIRouter(prefix="/api/admin/tools", tags=["admin-definition-settings"])

Kind = Literal["environments", "services"]
_KIND = {"environments": "environment", "services": "service"}


def _not_found(exc: NotFoundError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get("/{kind}/{record_id}/settings", response_model=SettingsResponse)
async def get_settings(kind: Kind, record_id: UUID, admin: AdminActor) -> SettingsResponse:
    """The declared settings with each one's value (a secret: only whether it is set)."""
    try:
        return await definition_settings.get_settings(record_id, _KIND[kind])
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.patch("/{kind}/{record_id}/settings", response_model=SettingsResponse)
async def patch_settings(
    kind: Kind, record_id: UUID, body: SettingsPatch, admin: AdminActor
) -> SettingsResponse:
    """Set ordinary settings (null: back to the default); effective on the next call."""
    try:
        return await definition_settings.update_settings(admin, record_id, body, _KIND[kind])
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.put("/{kind}/{record_id}/settings/secrets/{name}", response_model=SettingSecretStatus)
async def put_setting_secret(
    kind: Kind, record_id: UUID, name: str, body: SettingSecretBody, admin: AdminActor
) -> SettingSecretStatus:
    """Set or replace a secret setting. Write-only: the value is in no response."""
    try:
        stored = await definition_settings.set_secret(
            admin, record_id, name, body.value.get_secret_value(), _KIND[kind]
        )
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    return SettingSecretStatus(name=stored.name, updated_at=stored.updated_at)


@router.delete(
    "/{kind}/{record_id}/settings/secrets/{name}", status_code=status.HTTP_204_NO_CONTENT
)
async def delete_setting_secret(kind: Kind, record_id: UUID, name: str, admin: AdminActor) -> None:
    """Clear a secret setting's value."""
    try:
        await definition_settings.clear_secret(admin, record_id, name, _KIND[kind])
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
