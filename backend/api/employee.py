from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.auth.jwt import get_current_user
from backend.constants import (
    EMPLOYEE_PERSONA_HISTORY_DEFAULT_LIMIT,
    EMPLOYEE_PERSONA_HISTORY_MAX_LIMIT,
)
from backend.schemas.employee import (
    EmployeePersona,
    EmployeePersonaHistory,
    EmployeeSkill,
)
from backend.schemas.personal_skills import (
    PersonalSkillCreate,
    PersonalSkillUpdate,
    TeachableServer,
)
from backend.services.actor import Actor
from backend.services.employee_personas import get_persona_history, list_accessible_personas
from backend.services.errors import NotFoundError, ValidationError
from backend.services.personal_skills import create_personal_skill as _create_personal_skill
from backend.services.personal_skills import delete_personal_skill as _delete_personal_skill
from backend.services.personal_skills import list_teachable_servers as _list_teachable_servers
from backend.services.personal_skills import update_personal_skill as _update_personal_skill
from backend.services.rbac import list_accessible_skills

router = APIRouter(tags=["employee"])


# ⚠️ This response model must stay DEFINED IN THIS MODULE with this exact
# class name. It collides with the admin schema of the same name, so FastAPI
# emits it into OpenAPI under a module-path-suffixed component name
# (backend__api__employee__SkillResponse) — which the generated TypeScript
# type is named after. Subclassing the service-layer transfer shape
# (identical fields → identical emitted JSON schema) keeps the OpenAPI
# document stable while the service returns EmployeeSkill.


class SkillResponse(EmployeeSkill):
    pass


@router.get("/api/skills", response_model=list[SkillResponse])
async def list_skills(
    user: Annotated[Actor, Depends(get_current_user)],
):
    return await list_accessible_skills(user.id)


# ⚠️ Deliberately NOT following the SkillResponse same-name-subclass
# pattern above: `backend.schemas.personas.PersonaResponse`
# (the ADMIN persona detail shape) already ships as the bare,
# unsuffixed `PersonaResponse` TypeScript type, consumed throughout
# `apps/admin/app/admin/personas/`. Reusing that exact class name here would
# collide and force FastAPI to module-suffix BOTH — silently renaming the
# admin type out from under its existing consumers. `EmployeePersona` is used
# directly as the response model instead, emitting its own distinct
# `EmployeePersona` OpenAPI component with no collision either way.
@router.get("/api/personas", response_model=list[EmployeePersona])
async def list_personas(
    user: Annotated[Actor, Depends(get_current_user)],
):
    """Personas the caller may select for conversation routing — see
    ``backend.services.employee_personas`` for the
    accessibility rule."""
    return await list_accessible_personas(user.id)


@router.get("/api/personas/{persona_id}/history", response_model=EmployeePersonaHistory)
async def get_persona_history_route(
    persona_id: UUID,
    user: Annotated[Actor, Depends(get_current_user)],
    limit: Annotated[
        int, Query(ge=1, le=EMPLOYEE_PERSONA_HISTORY_MAX_LIMIT)
    ] = EMPLOYEE_PERSONA_HISTORY_DEFAULT_LIMIT,
):
    """The persona track record — the
     recent runs of the caller's own instances of blueprints attached to it and
     of their own automations on it. Backs the thread rows under each
     automation in the expanded Workforce persona card's Automations section
    ``limit`` is the rows PER AUTOMATION (default 3), not a total
     (its recent conversations are the conversation groups). See
     ``backend.services.employee_personas.get_persona_history`` for the
     ownership boundary and the query shape.

     404 when *persona_id* does not exist or is not one the caller can see
     — indistinguishable, same posture as every other ownership-scoped read
     in this codebase.
    """
    try:
        return await get_persona_history(user.id, persona_id, limit=limit)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Personal skills — "Teach a skill"
# ---------------------------------------------------------------------------
#
# Owner-only CRUD over the caller's OWN personal skills — never an admin
# surface (the admin REST and assistant-tool surfaces 404 a personal skill
# id outright, see backend.services.skills/personas/rbac). Registered under
# the same "/api/skills" prefix `list_skills` above already owns.


@router.get("/api/skills/teachable-tools", response_model=list[TeachableServer])
async def list_teachable_servers(
    user: Annotated[Actor, Depends(get_current_user)],
    persona_id: UUID,
):
    """ "Tools it may use" checklist data for the teach-a-skill composer
    — see ``backend.services.personal_skills.list_teachable_servers``
    for the rule (the tools the persona attaches
    that the caller's profile allows, grouped per attached server)."""
    try:
        return await _list_teachable_servers(user.id, persona_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.post("/api/skills", response_model=EmployeeSkill, status_code=status.HTTP_201_CREATED)
async def create_personal_skill(
    body: PersonalSkillCreate,
    user: Annotated[Actor, Depends(get_current_user)],
):
    """Create a personal skill owned by the caller — see
    ``backend.services.personal_skills.create_personal_skill``."""
    try:
        return await _create_personal_skill(user.id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.patch("/api/skills/{skill_id}", response_model=EmployeeSkill)
async def update_personal_skill(
    skill_id: UUID,
    patch: PersonalSkillUpdate,
    user: Annotated[Actor, Depends(get_current_user)],
):
    """Update the caller's OWN personal skill — 404 for a skill the caller
    doesn't own (never distinguished from "doesn't exist"), including a
    shared library skill or another user's personal skill."""
    try:
        return await _update_personal_skill(user.id, skill_id, patch)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.delete("/api/skills/{skill_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_personal_skill(
    skill_id: UUID,
    user: Annotated[Actor, Depends(get_current_user)],
):
    """Delete the caller's OWN personal skill — 404 for a skill the caller
    doesn't own."""
    try:
        await _delete_personal_skill(user.id, skill_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
