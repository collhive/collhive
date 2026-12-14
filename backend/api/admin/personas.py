"""Admin CRUD for personas + skill attachment + MCP
server attachment.

Every handler here is a thin wrapper: parse the request, call the shared
service layer (``backend.services.personas``), translate any raised
``backend.services.errors.ServiceError`` into this transport's HTTP status
code, and return. All business logic — validation, the DB writes, and the
``audit_admin_actions`` writes — lives in the service. Mirrors
the other admin CRUD routers.

Scope: admin authoring/display of personas and their attachments (see
``backend/services/personas.py``'s module docstring); users reach a persona
by being connected to it (``backend/api/admin/users.py``).
"""

from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from backend.api.admin.deps import AdminUser
from backend.schemas.personas import (
    PERSONA_REFUSAL_RESPONSES,
    PersonaAttachableServer,
    PersonaAttachableSkill,
    PersonaAttachSkillRequest,
    PersonaAutomationSummary,
    PersonaCreate,
    PersonaListItem,
    PersonaPatch,
    PersonaResponse,
    PersonaServerItem,
    PersonaServerSetRequest,
    PersonaSkillSummary,
)
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.persona_servers import detach_persona_server as _detach_server_service
from backend.services.persona_servers import (
    list_attachable_servers as _list_attachable_servers_service,
)
from backend.services.persona_servers import list_persona_servers as _list_servers_service
from backend.services.persona_servers import set_persona_server as _set_server_service
from backend.services.personas import attach_automation_to_persona as _attach_automation_service
from backend.services.personas import attach_skill_to_persona as _attach_skill_service
from backend.services.personas import create_persona as _create_persona_service
from backend.services.personas import delete_persona as _delete_persona_service
from backend.services.personas import detach_automation_from_persona as _detach_automation_service
from backend.services.personas import detach_skill_from_persona as _detach_skill_service
from backend.services.personas import get_persona as _get_persona_service
from backend.services.personas import list_attachable_skills as _list_attachable_skills_service
from backend.services.personas import list_personas as _list_personas_service
from backend.services.personas import update_persona as _update_persona_service

router = APIRouter(prefix="/api/admin/personas", tags=["admin-personas"])


@router.get("", response_model=list[PersonaListItem])
async def list_personas(admin: AdminUser):
    """Every persona (all are shared; an employee's personal skills live on
    their home persona and are never listed here)."""
    return await _list_personas_service()


@router.get("/{persona_id}", response_model=PersonaResponse)
async def get_persona(
    persona_id: UUID,
    admin: AdminUser,
):
    try:
        return await _get_persona_service(persona_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/{persona_id}/attachable-skills", response_model=list[PersonaAttachableSkill])
async def list_attachable_skills(
    persona_id: UUID,
    admin: AdminUser,
):
    try:
        return await _list_attachable_skills_service(persona_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "",
    response_model=PersonaResponse,
    status_code=status.HTTP_201_CREATED,
    responses=PERSONA_REFUSAL_RESPONSES,
)
async def create_persona(
    body: PersonaCreate,
    admin: AdminUser,
):
    try:
        return await _create_persona_service(admin, body)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.patch("/{persona_id}", response_model=PersonaResponse, responses=PERSONA_REFUSAL_RESPONSES)
async def patch_persona(
    persona_id: UUID,
    body: PersonaPatch,
    admin: AdminUser,
):
    try:
        return await _update_persona_service(admin, persona_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.delete("/{persona_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_persona(
    persona_id: UUID,
    admin: AdminUser,
):
    try:
        await _delete_persona_service(admin, persona_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post(
    "/{persona_id}/skills", response_model=PersonaSkillSummary, status_code=status.HTTP_200_OK
)
async def attach_skill(
    persona_id: UUID,
    body: PersonaAttachSkillRequest,
    admin: AdminUser,
):
    try:
        return await _attach_skill_service(admin, persona_id, body.skill_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.delete("/{persona_id}/skills/{skill_id}", status_code=status.HTTP_204_NO_CONTENT)
async def detach_skill(
    persona_id: UUID,
    skill_id: UUID,
    admin: AdminUser,
):
    try:
        await _detach_skill_service(admin, persona_id, skill_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/{persona_id}/automations/{blueprint_id}",
    response_model=PersonaAutomationSummary,
    status_code=status.HTTP_200_OK,
)
async def attach_automation(
    persona_id: UUID,
    blueprint_id: UUID,
    admin: AdminUser,
):
    try:
        return await _attach_automation_service(admin, persona_id, blueprint_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.delete("/{persona_id}/automations/{blueprint_id}", status_code=status.HTTP_204_NO_CONTENT)
async def detach_automation(
    persona_id: UUID,
    blueprint_id: UUID,
    admin: AdminUser,
):
    try:
        await _detach_automation_service(admin, persona_id, blueprint_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Attached MCP servers
# ---------------------------------------------------------------------------


@router.get("/{persona_id}/servers", response_model=list[PersonaServerItem])
async def list_persona_servers(
    persona_id: UUID,
    admin: AdminUser,
):
    try:
        return await _list_servers_service(persona_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/{persona_id}/attachable-servers", response_model=list[PersonaAttachableServer])
async def list_attachable_servers(
    persona_id: UUID,
    admin: AdminUser,
):
    try:
        return await _list_attachable_servers_service(persona_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.put("/{persona_id}/servers/{server_id}", response_model=PersonaServerItem)
async def set_persona_server(
    persona_id: UUID,
    server_id: UUID,
    body: PersonaServerSetRequest,
    admin: AdminUser,
):
    try:
        return await _set_server_service(admin, persona_id, server_id, body.tool_names)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.delete("/{persona_id}/servers/{server_id}", status_code=status.HTTP_204_NO_CONTENT)
async def detach_persona_server(
    persona_id: UUID,
    server_id: UUID,
    admin: AdminUser,
):
    try:
        await _detach_server_service(admin, persona_id, server_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
