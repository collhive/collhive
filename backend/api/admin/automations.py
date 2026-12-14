"""Admin CRUD + graph authoring for the admin blueprint-AUTHORING domain.

Prefix: /api/admin/automation-blueprints
Auth:   admin users only (``AdminUser`` dep).

The first admin-portal surface that WRITES an ``automations.user_id IS
NULL`` row — see ``backend/services/automation_blueprints_admin.py``'s
module docstring for the full design rationale (why this is a separate
schema/service family from the user-facing ``AutomationOut``/
``BlueprintOut`` shapes, and why graph save/validate are NOT thin wrappers
around ``backend/services/automation_graph.py``'s own functions despite
sharing their request/response schemas and validation core).

Every handler here is a thin wrapper: parse the request, call the shared
service layer, translate any raised ``backend.services.errors.ServiceError``
(or ``GraphValidationFailedError``) into this transport's HTTP status code,
and return — mirrors ``backend/api/admin/personas.py``/``automation_blocks.py``
exactly. Admins author ``delivery/chat`` blueprints only today — a
``delivery/webhook`` step in a save/validate payload is rejected with 422
(deferred; see the service module's docstring).
"""

from __future__ import annotations

from contextlib import contextmanager
from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from backend.api.admin.deps import AdminUser
from backend.schemas.automation_blueprints_admin import (
    BlueprintAdminCreate,
    BlueprintAdminDetail,
    BlueprintAdminListItem,
    BlueprintAdminPatch,
    BlueprintGraphSave,
)
from backend.schemas.automations import (
    AutomationGraphSave,
    GraphValidateResponse,
    GraphValidationErrorResponse,
)
from backend.services.automation_blueprints_admin import create_blueprint as _create_blueprint
from backend.services.automation_blueprints_admin import delete_blueprint as _delete_blueprint
from backend.services.automation_blueprints_admin import get_blueprint as _get_blueprint
from backend.services.automation_blueprints_admin import list_blueprints as _list_blueprints
from backend.services.automation_blueprints_admin import publish_blueprint as _publish_blueprint
from backend.services.automation_blueprints_admin import (
    save_blueprint_graph as _save_blueprint_graph,
)
from backend.services.automation_blueprints_admin import unpublish_blueprint as _unpublish_blueprint
from backend.services.automation_blueprints_admin import update_blueprint as _update_blueprint
from backend.services.automation_blueprints_admin import validate_blueprint_graph as _validate_graph
from backend.services.automation_graph import GraphValidationFailedError
from backend.services.errors import ConflictError, NotFoundError

router = APIRouter(prefix="/api/admin/automation-blueprints", tags=["admin-automation-blueprints"])


@contextmanager
def _translate_service_errors():
    """Mirrors ``backend/api/automations.py``'s own ``_translate_service_errors``
    for this router's narrower error surface: ``NotFoundError`` -> 404,
    ``ConflictError`` -> 409, ``GraphValidationFailedError`` -> 422 with the
    full field-addressable ``GraphValidationIssue`` list as ``detail``
    (the codegen-declared ``GraphValidationErrorResponse`` shape)."""
    try:
        yield
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
    except ConflictError as e:
        # `e.detail` carries a structured payload for callers whose 409
        # needs more than a plain message (e.g. the confirm-required gate's
        # machine-readable `{code, flag, affected_instances, message}`)
        # falls back to the plain string for
        # every pre-existing ConflictError call site in this router (delete
        # 409, stale-graph version conflict), which pass no detail.
        raise HTTPException(
            status.HTTP_409_CONFLICT, e.detail if e.detail is not None else str(e)
        ) from e
    except GraphValidationFailedError as e:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            [i.model_dump(mode="json") for i in e.issues],
        ) from e


@router.get("", response_model=list[BlueprintAdminListItem])
async def list_blueprints(admin: AdminUser):
    return await _list_blueprints()


@router.get("/{blueprint_id}", response_model=BlueprintAdminDetail)
async def get_blueprint(blueprint_id: UUID, admin: AdminUser):
    with _translate_service_errors():
        return await _get_blueprint(blueprint_id)


@router.post("", response_model=BlueprintAdminDetail, status_code=status.HTTP_201_CREATED)
async def create_blueprint(body: BlueprintAdminCreate, admin: AdminUser):
    return await _create_blueprint(admin, body)


@router.patch("/{blueprint_id}", response_model=BlueprintAdminDetail)
async def update_blueprint(blueprint_id: UUID, body: BlueprintAdminPatch, admin: AdminUser):
    with _translate_service_errors():
        return await _update_blueprint(admin, blueprint_id, body)


@router.delete("/{blueprint_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_blueprint(blueprint_id: UUID, admin: AdminUser):
    with _translate_service_errors():
        await _delete_blueprint(admin, blueprint_id)


@router.post("/{blueprint_id}/publish", response_model=BlueprintAdminDetail)
async def publish_blueprint(blueprint_id: UUID, admin: AdminUser):
    with _translate_service_errors():
        return await _publish_blueprint(admin, blueprint_id)


@router.post("/{blueprint_id}/unpublish", response_model=BlueprintAdminDetail)
async def unpublish_blueprint(blueprint_id: UUID, admin: AdminUser):
    with _translate_service_errors():
        return await _unpublish_blueprint(admin, blueprint_id)


@router.put(
    "/{blueprint_id}/graph",
    response_model=BlueprintAdminDetail,
    responses={422: {"model": GraphValidationErrorResponse}},
)
async def save_blueprint_graph(blueprint_id: UUID, body: BlueprintGraphSave, admin: AdminUser):
    with _translate_service_errors():
        return await _save_blueprint_graph(admin, blueprint_id, body)


@router.post("/{blueprint_id}/graph/validate", response_model=GraphValidateResponse)
async def validate_blueprint_graph(blueprint_id: UUID, body: AutomationGraphSave, admin: AdminUser):
    with _translate_service_errors():
        return await _validate_graph(blueprint_id, body)
