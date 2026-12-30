"""Read-only Admin Control tools over the Personas domain.

Mirrors ``backend/admin_agent/tools/skills.py`` — every tool calls the
shared service layer (``backend/services/personas.py``,
``backend/services/persona_servers.py``) — never reimplement
admin logic — and are ``mutating=False``, so the confirm-gate in
``wrapper.run_admin_tool`` is a no-op for them in practice.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.personas import (
    PersonaAttachableSkill,
    PersonaListItem,
    PersonaResponse,
    PersonaServerItem,
)
from backend.services.actor import Actor
from backend.services.persona_servers import list_persona_servers as _list_persona_servers_service
from backend.services.personas import get_persona as _get_persona_service
from backend.services.personas import list_attachable_skills as _list_attachable_skills_service
from backend.services.personas import list_personas as _list_personas_service


class ListPersonasInput(BaseModel):
    """Lists every persona; takes no arguments."""


class GetPersonaInput(BaseModel):
    persona_id: UUID


class ListAttachableSkillsInput(BaseModel):
    persona_id: UUID


class ListPersonaServersInput(BaseModel):
    persona_id: UUID


@admin_tool(
    name="list_personas",
    mutating=False,
    input_model=ListPersonasInput,
    description=(
        "List every persona (id, name, description, its ordered models "
        "list of models and model chains — entry 1 the first choice — "
        "and check_models, its Answer check list, empty = no answer check, "
        "enabled flag, tool-call "
        "limits per answer — the optional tool_call_hard_limit (null = off, "
        "unlimited), the optional tool_call_soft_limit and "
        "automation_tool_call_hard_limit (the hard limit of an automation "
        "step run as the persona; null = off) and tool_failure_retry_limit "
        "(failed tool calls in a row before the answer stops, 1-100) — and counts "
        "of attached skills/automations and "
        "connected users); employees' personal skills are never shown or "
        "counted. Read-only."
    ),
)
async def list_personas(args: ListPersonasInput, *, actor: Actor) -> list[PersonaListItem]:
    return await _list_personas_service()


@admin_tool(
    name="get_persona",
    mutating=False,
    input_model=GetPersonaInput,
    description=(
        "Get full details of one persona by its id — its ordered models "
        'list (each entry {"model_id": …} or '
        '{"chain_id": …}, a model chain expanding to its models in '
        "order; entry 1 is the first choice), its check_models (the Answer "
        "check list — same entry shape; empty = the persona offers no answer "
        "check), its tool-call limits per "
        "answer (tool_call_hard_limit — null "
        "= off, unlimited; tool_call_soft_limit — null = never ask; "
        "automation_tool_call_hard_limit — null = off, unlimited; "
        "tool_failure_retry_limit — failed tool calls in a row before the "
        "answer stops), its "
        "attached skills "
        "(each with tool count, server names, resolved read-only/read-write "
        "classification, and which OTHER personas also have that skill "
        "attached), its attached automation blueprints, and how many users "
        "are connected to it. Read-only."
    ),
)
async def get_persona(args: GetPersonaInput, *, actor: Actor) -> PersonaResponse:
    return await _get_persona_service(args.persona_id)


@admin_tool(
    name="list_attachable_skills",
    mutating=False,
    input_model=ListAttachableSkillsInput,
    description=(
        "List every shared-library skill that CAN be attached to a persona "
        "(by persona_id) via attach_skill_to_persona — the full candidate "
        "catalog (display name, tool count, server names, tool names, "
        "resolved read-only/read-write classification), resolved relative "
        "to THIS persona: 'attached' is true if the skill is already "
        "attached to this persona, and 'other_personas' names every OTHER "
        "persona that also has it attached (the 'also in Finance' signal). "
        "A personal skill (owned by an employee, never admin-authored) "
        "never appears here, exactly as it never appears over the admin "
        "REST API. Read-only."
    ),
)
async def list_attachable_skills(
    args: ListAttachableSkillsInput, *, actor: Actor
) -> list[PersonaAttachableSkill]:
    return await _list_attachable_skills_service(args.persona_id)


@admin_tool(
    name="list_persona_tools",
    mutating=False,
    input_model=ListPersonaServersInput,
    description=(
        "List the MCP servers attached to a persona (by persona_id): for each, "
        "the server's id, name, display name, kind, enabled flag and "
        "credential scope; tool_names as stored (null = every tool in the "
        "server's manifest, following it; a list = exactly those tools); the "
        "server's current manifest_tool_names; and effective_tool_names, what "
        "the attachment reaches today. An attachment is a live grant: every "
        "user connected to the persona may have its tools called on their "
        "behalf in chat (narrowed only by their security profile). Read-only."
    ),
)
async def list_persona_tools(
    args: ListPersonaServersInput, *, actor: Actor
) -> list[PersonaServerItem]:
    return await _list_persona_servers_service(args.persona_id)
