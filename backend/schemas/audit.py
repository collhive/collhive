"""Response schemas for the admin audit log read endpoints.

Moved by name from ``backend/api/admin/audit.py`` so the service layer
(``backend/services/audit.py``) can build them without importing from the API
package. Class names are unchanged — they feed the OpenAPI schema and the
TypeScript codegen, which key on the name, not the module path.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from backend.db.constants import OauthEventType


class AuditUsageCost(BaseModel):
    """The row's stored cost snapshot: the total of the priced calls as a
    decimal string, whether it is partial, and one entry per counted call."""

    cost_usd: str
    partial: bool
    details: list[dict] | None = None


class AuditEventResponse(BaseModel):
    id: UUID
    timestamp: datetime
    user_id: UUID
    user_email: str | None = None
    user_display_name: str | None = None
    user_role: str
    # Set on an Answer check's own row: the message whose answer it reviewed.
    answer_check_message_id: UUID | None = None
    # Migration 0222: true on the row an "Improve my prompt" call wrote.
    prompt_improvement: bool = False
    skill_group: str | None
    skill_name: str | None
    supervisor_model_id: UUID | None
    subagent_model_id: UUID | None
    # The server's current display name, else the name recorded at call time
    # ``mcp_server_id`` is NULL for a deleted server.
    mcp_server: str | None
    mcp_server_id: UUID | None = None
    mcp_tool: str | None
    arguments: dict | None
    response_summary: str | None
    latency_ms: int | None
    status: str
    # What the curated Event Details panel renders.
    conversation_id: UUID | None = None
    token_usage: dict | None = None
    usage_cost: AuditUsageCost | None = None
    dispatch_via: str | None = None
    # How a failed turn failed: the code the ``turn_error`` trace row carries, where
    # (``routing | model | tool | answer | other``) and the exception's CLASS name.
    # Never the exception text. NULL on a row that did not fail, and on old rows.
    error_code: str | None = None
    error_phase: str | None = None
    error_type: str | None = None
    # The models' display names, resolved at read time; an unknown id reads as the id.
    supervisor_model_name: str | None = None
    subagent_model_name: str | None = None

    model_config = {"from_attributes": True}


class AuditEventPage(BaseModel):
    """One keyset page of the tool-call search; ``next_cursor`` is
    None on the last page."""

    items: list[AuditEventResponse]
    next_cursor: str | None = None


class TraceEventResponse(BaseModel):
    id: UUID
    audit_event_id: UUID
    sequence: int
    event_type: str
    actor: str
    payload: dict | None
    timestamp: datetime

    model_config = {"from_attributes": True}


class AdminActionResolutionResponse(BaseModel):
    id: UUID
    action_id: UUID
    resolution: str
    confirmed_payload: dict | None
    tables_written: list[str] | None
    resolved_at: datetime

    model_config = {"from_attributes": True}


class AdminActionResponse(BaseModel):
    id: UUID
    timestamp: datetime
    # NULL for a row the system wrote itself (``automatic``): an automatic publish.
    admin_user_id: UUID | None = None
    admin_user_email: str | None = None
    # "CollHive (automatic)" for such a row.
    admin_user_display_name: str | None = None
    automatic: bool = False
    action_type: str
    prompt: str | None
    draft_payload: dict | None
    agent_actions: list[dict] | None
    tables_written: list[str] | None
    status: str
    resolution: AdminActionResolutionResponse | None = None

    model_config = {"from_attributes": True}


class OauthEventResponse(BaseModel):
    id: UUID
    timestamp: datetime
    user_id: UUID
    user_email: str | None = None
    user_display_name: str | None = None
    # Nullable since migration 0096 — ON DELETE SET NULL, so a
    # server with consent history can be deleted. `mcp_server_name` is the
    # denormalised display name captured at write time; the listing shows the
    # server's current display name instead while it still exists.
    mcp_server_id: UUID | None
    mcp_server_name: str
    event_type: OauthEventType
    payload: dict | None

    model_config = {"from_attributes": True}
