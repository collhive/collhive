"""Admin CRUD for the automation block library (thinned to a pure REST adapter).

Prefix: /api/admin/automation-blocks
Auth:   admin users only (get_admin_user dep).

Admins use these endpoints to author and manage the block library —
the set of triggers, conditions, and action templates that users compose
into automations.  The user-facing read endpoint (GET /api/automations/blocks)
is unchanged and is NOT admin-gated.

Every handler here is a thin wrapper: parse the request, call the shared
service layer (``backend.services.automation_blocks``), translate any
raised ``backend.services.errors.ServiceError`` into this transport's HTTP
status code, and return. All business logic — validation, the DB write, the
``audit_admin_actions`` write, and (if one is ever added) cache invalidation
— lives in the service, so the REST path and a future Admin Control MCP
tool produce identical rows regardless of entry path. See
that module's docstring for the delete-guard rationale
(``automation_steps.block_id`` is ``ON DELETE RESTRICT``).
"""

from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from backend.api.admin.deps import AdminActor
from backend.schemas.automations import BlockCreate, BlockResponse, BlockUpdate
from backend.services.automation_blocks import (
    create_automation_block,
    delete_automation_block,
    get_automation_block,
    list_automation_blocks,
    update_automation_block,
)
from backend.services.errors import ConflictError, NotFoundError, ValidationError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/automation-blocks", tags=["admin-automation-blocks"])


# ---------------------------------------------------------------------------
# GET /api/admin/automation-blocks
# ---------------------------------------------------------------------------


@router.get("", response_model=list[BlockResponse])
async def list_blocks(
    admin: AdminActor,
) -> list[BlockResponse]:
    """List ALL automation blocks (enabled and disabled).

    Admins see the full library; the user-facing endpoint
    (GET /api/automations/blocks) returns only enabled action blocks.
    """
    return await list_automation_blocks(admin)


# ---------------------------------------------------------------------------
# POST /api/admin/automation-blocks
# ---------------------------------------------------------------------------


@router.post("", response_model=BlockResponse, status_code=status.HTTP_201_CREATED)
async def create_block(
    body: BlockCreate,
    admin: AdminActor,
) -> BlockResponse:
    """Create a new automation block.

    Validates ``kind`` and ``max_autonomy`` (enum values).
    ``config``, ``parameter_schema``, and ``caps`` default to ``{}``
    when not supplied.

    If ``required_skill_id`` is provided, validates that the skill exists (→ 400
    if not).  The admin UI for this field is separate; this endpoint just
    accepts/persists/validates it.
    """
    try:
        return await create_automation_block(admin, body)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# GET /api/admin/automation-blocks/{id}
# ---------------------------------------------------------------------------


@router.get("/{block_id}", response_model=BlockResponse)
async def get_block(
    block_id: UUID,
    admin: AdminActor,
) -> BlockResponse:
    """Return a single block by id (404 if not found)."""
    try:
        return await get_automation_block(admin, block_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# PATCH /api/admin/automation-blocks/{id}
# ---------------------------------------------------------------------------


@router.patch("/{block_id}", response_model=BlockResponse)
async def update_block(
    block_id: UUID,
    body: BlockUpdate,
    admin: AdminActor,
) -> BlockResponse:
    """Partially update an automation block.

    Only fields present in the request body are applied (``exclude_unset``).
    Enum values (``kind``, ``max_autonomy``) are validated on the Pydantic model.

    If ``required_skill_id`` is provided (non-null), validates that the skill
    exists (→ 400 if not).  Send ``null`` to clear the field (block becomes
    always visible).
    """
    try:
        return await update_automation_block(admin, block_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# DELETE /api/admin/automation-blocks/{id}
# ---------------------------------------------------------------------------


@router.delete("/{block_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_block(
    block_id: UUID,
    admin: AdminActor,
) -> None:
    """Delete an automation block.

    Returns 404 when the block does not exist.
    Returns 409 when the block is referenced by one or more ``automation_steps``
    rows (ON DELETE RESTRICT) — the caller must delete or reassign those steps
    first.  This pre-check prevents the DB from raising an IntegrityError.
    """
    try:
        await delete_automation_block(admin, block_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
