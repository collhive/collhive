"""The ``tool_confirm`` trace row of a finished card: its payload and
the once-per-card check, mirroring ``backend.services.user_choices``."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import TraceEventType
from backend.db.models.governance import AgentTraceEvent, AuditEvent


def trace_payload(record: dict[str, Any], prompt_id: UUID | None = None) -> dict[str, Any]:
    """The ``tool_confirm`` row's payload for a finished card
    (``resume.tool_confirm_record``): which tool of which server, the arguments
    exactly as the tool call itself records them (a built-in tool's redacted
    form), and how the card ended - approved | declined | expired."""
    return {
        "call_id": record.get("call_id", ""),
        "prompt_id": str(prompt_id) if prompt_id is not None else "",
        "server": record["server"],
        "tool": record["tool"],
        "arguments": record["arguments"],
        "outcome": record["outcome"],
    }


async def confirm_recorded(
    db: AsyncSession, conversation_id: UUID, call_id: str, prompt_id: UUID | None = None
) -> bool:
    """Whether a ``tool_confirm`` row for the card of *call_id* of the turn whose
    prompt is *prompt_id* already exists: a requeued resumed attempt must not
    write the row (or the audit step) a second time."""
    if not call_id:
        return False
    count = (
        await db.execute(
            select(func.count())
            .select_from(AgentTraceEvent)
            .join(AuditEvent, AuditEvent.id == AgentTraceEvent.audit_event_id)
            .where(
                AuditEvent.conversation_id == conversation_id,
                AgentTraceEvent.event_type == TraceEventType.TOOL_CONFIRM.value,
                AgentTraceEvent.payload["call_id"].astext == call_id,
                func.coalesce(AgentTraceEvent.payload["prompt_id"].astext, "")
                == (str(prompt_id) if prompt_id is not None else ""),
            )
        )
    ).scalar_one()
    return count > 0
