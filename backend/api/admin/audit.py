"""Admin audit log read endpoints (thinned to a pure REST adapter).

Read-only views over the four governance tables. Used by the Admin Portal
audit viewer to display employee tool calls and admin actions.

Every handler is a thin wrapper: parse the request, call the shared service
layer (``backend.services.audit``), translate any raised
``backend.services.errors.ServiceError`` into this transport's HTTP status
code, and return. Queries — including the display-name outerjoins — live in
the service. Response schemas moved by name to ``backend/schemas/audit.py``.

Endpoint function names are preserved exactly (they double as FastAPI's
default ``operationId``, which the TypeScript codegen depends on).
"""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status

from backend.api.admin.deps import AdminUser
from backend.constants import (
    AUDIT_SEARCH_DEFAULT_LIMIT,
    AUDIT_SEARCH_MAX_LIMIT,
    AUDIT_SEARCH_MAX_Q_LENGTH,
)
from backend.db.constants import AuditStatus
from backend.schemas.audit import (
    AdminActionResponse,
    AuditEventPage,
    AuditEventResponse,
    OauthEventResponse,
    TraceEventResponse,
)
from backend.services.audit import get_admin_action as _get_admin_action_service
from backend.services.audit import get_audit_event as _get_audit_event_service
from backend.services.audit import list_admin_actions as _list_admin_actions_service
from backend.services.audit import list_audit_events as _list_audit_events_service
from backend.services.audit import list_oauth_events as _list_oauth_events_service
from backend.services.audit import list_trace_events as _list_trace_events_service
from backend.services.errors import NotFoundError, ValidationError

router = APIRouter(prefix="/api/admin/audit", tags=["admin-audit"])


@router.get("/events", response_model=AuditEventPage)
async def list_audit_events(
    admin: AdminUser,
    q: str | None = Query(None, max_length=AUDIT_SEARCH_MAX_Q_LENGTH),
    status_filter: AuditStatus | None = Query(None, alias="status"),
    user_id: UUID | None = None,
    mcp_server_id: UUID | None = None,
    time_from: datetime | None = Query(None, alias="from"),
    time_to: datetime | None = Query(None, alias="to"),
    limit: int = Query(AUDIT_SEARCH_DEFAULT_LIMIT, ge=1, le=AUDIT_SEARCH_MAX_LIMIT),
    cursor: str | None = None,
):
    try:
        return await _list_audit_events_service(
            q=q,
            status=status_filter,
            user_id=user_id,
            mcp_server_id=mcp_server_id,
            time_from=time_from,
            time_to=time_to,
            limit=limit,
            cursor=cursor,
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=exc.status_code or status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc


@router.get("/events/{event_id}", response_model=AuditEventResponse)
async def get_audit_event(
    event_id: UUID,
    admin: AdminUser,
):
    try:
        return await _get_audit_event_service(event_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/events/{event_id}/trace", response_model=list[TraceEventResponse])
async def list_trace_events(
    event_id: UUID,
    admin: AdminUser,
):
    return await _list_trace_events_service(event_id)


@router.get("/admin-actions", response_model=list[AdminActionResponse])
async def list_admin_actions(
    admin: AdminUser,
    limit: int = 100,
):
    return await _list_admin_actions_service(limit=limit)


@router.get("/admin-actions/{action_id}", response_model=AdminActionResponse)
async def get_admin_action(
    action_id: UUID,
    admin: AdminUser,
):
    try:
        return await _get_admin_action_service(action_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/oauth-events", response_model=list[OauthEventResponse])
async def list_oauth_events(
    admin: AdminUser,
    event_type: str | None = None,
    limit: int = 100,
):
    return await _list_oauth_events_service(event_type=event_type, limit=limit)
