"""AI-assisted skill description drafting.

Takes the selected MCP tool's name, description, and input schema and runs a
single-purpose structured LLM call to produce a concise LLM-facing skill
description: what employees see when they pick the skill with `/`, and
the tool description the model reads when the skill runs.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import BaseModel
from pydantic_ai import Agent

from backend.agents.backups import require_admin_agent_models
from backend.agents.llm import release_session_during_retry_waits, run_agent_with_retry_fallback
from backend.providers.registry import resolve_model

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_MAX_SCHEMA_CHARS = 4_000


class SkillDescriptionDraft(BaseModel):
    description: str


async def draft_skill_description(
    tool_name: str,
    tool_description: str | None,
    tool_input_schema: dict | None,
    db: AsyncSession,
    *,
    audit_event_id: UUID | None = None,
    seq: list[int] | None = None,
    usage_out: list[dict] | None = None,
) -> SkillDescriptionDraft:
    """Generate a concise LLM-facing skill description from a tool's metadata.

    Raises ``ValueError`` if the admin agent model is not configured in
    ``system_config``.  Raises ``ModelNotFoundError`` / ``ModelUnavailableError``
    (from :mod:`backend.providers.registry`) if the configured model cannot be
    resolved.
    """
    resolved = await require_admin_agent_models(db, resolve=resolve_model)
    model, backups = resolved.model, resolved.backups

    schema_text = json.dumps(tool_input_schema or {})
    if len(schema_text) > _MAX_SCHEMA_CHARS:
        schema_text = schema_text[:_MAX_SCHEMA_CHARS] + " ... [truncated]"

    prompt = (
        "You write skill descriptions for an AI orchestration platform. "
        "Employees read this description when choosing the skill, and the model reads it "
        "as the tool's description when the skill runs. "
        "Given the MCP tool below, write a concise 2–4 sentence plain-prose description: "
        "what it does, when to use it, key inputs, and whether it is read-only or "
        "destructive if that is evident from the schema. "
        "Do not use markdown headers or bullet points — plain prose only.\n\n"
        f"Tool name: {tool_name}\n"
        f"Tool description: {tool_description or '(none)'}\n"
        f"Tool input schema (JSON): {schema_text}"
    )

    agent: Agent[None, SkillDescriptionDraft] = Agent(model, output_type=SkillDescriptionDraft)
    # A model retry's wait commits *db* first (the
    # caller's open session), so it is never held "idle in transaction".
    with release_session_during_retry_waits(db):
        result = await run_agent_with_retry_fallback(
            agent,
            prompt,
            backups=backups,
            audit_event_id=audit_event_id,
            seq=seq,
            actor="admin_agent",
            agent_purpose="skill_description_draft",
            usage_out=usage_out,
        )
    return result.output
