"""Admin CRUD for skills (thinned to a pure REST adapter, mirroring
``backend/api/admin/automation_blocks.py``).

Every handler here is a thin wrapper: parse the request, call the shared
service layer (``backend.services.skills``), translate any raised
``backend.services.errors.ServiceError`` into this transport's HTTP status
code, and return. All business logic — validation, the DB write, and the
``audit_admin_actions`` write — lives in the service, so the REST path and
the Admin Control MCP tools (``backend/admin_agent/tools/skills.py`` /
``skills_write.py``) produce identical rows regardless of entry path.

Bulk creation and AI-assisted description drafting became their own service
functions (``bulk_create_skills`` / ``draft_description``) —
they remain admin-UI-only helpers, not part of the single-skill CRUD surface
the Admin Control tools expose (see ``backend/services/skills.py``'s module
docstring for why bulk isn't routed through ``create_skill``).

Endpoint function names are preserved exactly from the pre-refactor
inline-CRUD version (they double as FastAPI's default ``operationId``,
which the TypeScript codegen pipeline depends on) — do not rename them.
"""

from uuid import UUID

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

from backend.admin_agent.skill_description import SkillDescriptionDraft
from backend.api.admin.deps import AdminActor, AdminUser
from backend.schemas.model_settings import MODEL_SETTING_REFUSAL_RESPONSES
from backend.schemas.skills import (
    BulkSkillCreate,
    BulkSkillResult,
    SkillCreate,
    SkillResponse,
    SkillUpdate,
)
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.skills import bulk_create_skills as _bulk_create_skills_service
from backend.services.skills import create_skill as _create_skill_service
from backend.services.skills import delete_skill as _delete_skill_service
from backend.services.skills import draft_description as _draft_description_service
from backend.services.skills import get_skill as _get_skill_service
from backend.services.skills import list_skills as _list_skills_service
from backend.services.skills import update_skill as _update_skill_service

router = APIRouter(prefix="/api/admin/skills", tags=["admin-skills"])


# ---------------------------------------------------------------------------
# GET /api/admin/skills
# ---------------------------------------------------------------------------


@router.get("", response_model=list[SkillResponse])
async def list_skills(
    admin: AdminActor,
    persona_id: UUID | None = None,
):
    return await _list_skills_service(persona_id)


# ---------------------------------------------------------------------------
# GET /api/admin/skills/{skill_id}
# ---------------------------------------------------------------------------


@router.get("/{skill_id}", response_model=SkillResponse)
async def get_skill(
    skill_id: UUID,
    admin: AdminActor,
):
    try:
        return await _get_skill_service(skill_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# POST /api/admin/skills
# ---------------------------------------------------------------------------


@router.post(
    "",
    response_model=SkillResponse,
    status_code=status.HTTP_201_CREATED,
    responses=MODEL_SETTING_REFUSAL_RESPONSES,
)
async def create_skill(
    body: SkillCreate,
    admin: AdminActor,
):
    try:
        return await _create_skill_service(admin, body)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# PATCH /api/admin/skills/{skill_id}
# ---------------------------------------------------------------------------


@router.patch(
    "/{skill_id}", response_model=SkillResponse, responses=MODEL_SETTING_REFUSAL_RESPONSES
)
async def patch_skill(
    skill_id: UUID,
    body: SkillUpdate,
    admin: AdminActor,
):
    try:
        return await _update_skill_service(admin, skill_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


# ---------------------------------------------------------------------------
# DELETE /api/admin/skills/{skill_id}
# ---------------------------------------------------------------------------


@router.delete("/{skill_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_skill(
    skill_id: UUID,
    admin: AdminActor,
):
    try:
        await _delete_skill_service(admin, skill_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Bulk skill creation
# ---------------------------------------------------------------------------


@router.post("/bulk", response_model=BulkSkillResult, status_code=status.HTTP_200_OK)
async def bulk_create_skills(
    body: BulkSkillCreate,
    admin: AdminUser,
) -> BulkSkillResult:
    """Bulk-create one library skill per tool of a single MCP server.

    See ``backend.services.skills.bulk_create_skills`` for the per-tool
    skip/create rules and the single-summary-audit-row semantics.
    """
    try:
        return await _bulk_create_skills_service(admin, body)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# AI-assisted description drafting
# ---------------------------------------------------------------------------


class DraftDescriptionRequest(BaseModel):
    mcp_server_id: UUID
    mcp_tool: str


@router.post("/draft-description", response_model=SkillDescriptionDraft)
async def draft_description(
    body: DraftDescriptionRequest,
    admin: AdminUser,
) -> SkillDescriptionDraft:
    """Generate a draft LLM-facing skill description from a tool's own metadata.

    Returns 404 if the MCP server is not found, 400 if the tool name is not
    found on that server, and 400 (not 500) if the admin agent model is not
    configured. See ``backend.services.skills.draft_description``.
    """
    try:
        return await _draft_description_service(admin, body.mcp_server_id, body.mcp_tool)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
