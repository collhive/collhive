from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel


class AuditEvent(BaseModel):
    id: UUID
    timestamp: datetime
    user_id: UUID
    user_role: str
    skill_group: str | None
    skill_name: str | None
    supervisor_model_id: UUID | None
    subagent_model_id: UUID | None
    token_usage: dict[str, Any] | None
    mcp_server: str | None
    mcp_server_id: UUID | None = None
    mcp_tool: str | None
    arguments: dict[str, Any] | None
    response_summary: str | None
    latency_ms: int | None
    status: str
    conversation_id: UUID | None
    # Non-NULL when the tool was dispatched via a relay rather than a backend-executed call.
    # 'local_relay' — dispatched via the Electron local-MCP relay (client-reported result).
    dispatch_via: str | None
    # Set when the turn was triggered by an automation run; NULL for chat turns.
    automation_id: UUID | None
    # 'scheduled' | 'manual' — how the automation run was started.
    # NULL whenever automation_id is NULL.
    automation_trigger: str | None = None
    # Migration 0090 — additive, nullable, unread by any code
    # yet. See AuditEvent (ORM, backend/db/models/governance.py)'s matching
    # column comment.
    automation_instance_id: UUID | None = None
    # Migration 0169: the cost snapshot written with the row; all
    # None on a row from before it. See the ORM columns' comment.
    cost_usd: Decimal | None = None
    cost_partial: bool | None = None
    cost_details: list[dict[str, Any]] | None = None
    continues_audit_event_id: UUID | None = None
    # Migration 0221: set on an Answer check's own row (the message it reviewed).
    answer_check_message_id: UUID | None = None
    # Migration 0222: true on the row an "Improve my prompt" call wrote.
    prompt_improvement: bool = False
    # Migration 0199: how a failed turn failed; see the ORM columns' comment.
    error_code: str | None = None
    error_phase: str | None = None
    error_type: str | None = None


class AgentTraceEvent(BaseModel):
    id: UUID
    audit_event_id: UUID
    sequence: int
    event_type: str
    actor: str
    payload: dict[str, Any] | None
    timestamp: datetime


class AdminAction(BaseModel):
    id: UUID
    timestamp: datetime
    admin_user_id: UUID | None
    action_type: str
    prompt: str | None
    draft_payload: dict[str, Any] | None
    confirmed_payload: dict[str, Any] | None
    agent_actions: list[dict[str, Any]] | None
    tables_written: list[str] | None
    agent_trace_id: UUID | None
    status: str


class AdminActionResolution(BaseModel):
    id: UUID
    action_id: UUID
    resolution: str
    confirmed_payload: dict[str, Any] | None
    tables_written: list[str] | None
    resolved_at: datetime
