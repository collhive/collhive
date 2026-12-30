"""Mutating Admin Control tools over the Personas domain.

``mutating=True`` tools, each a thin adapter over a write service
(``backend.services.personas``; ``backend.services.persona_servers`` for the
server attachments) — this module reimplements NO write logic
itself, only translates between the tool-call shape and the service's
``(actor, ...) -> output`` signature. Mirrors
``backend/admin_agent/tools/skills_write.py`` exactly. Every call to any of
these tools is routed through ``wrapper.run_admin_tool``'s confirm
gate (never invoked directly): a mutating tool call is BLOCKED until an
explicit admin ``approved=True`` decision.

``ServiceError`` subclasses raised by the service (``NotFoundError`` /
``ConflictError`` / ``ValidationError``) are NOT caught here — the wrapper's
step 3 already maps any ``ServiceError`` to a clean ``error``
``AdminToolResult``, so catching it again here would be redundant.

Tool descriptions are deliberately MECHANICAL: each
says what the tool does and its required args, and invents no
preserve/clear semantics beyond what the service actually implements.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.schemas.personas import (
    PersonaAutomationSummary,
    PersonaCreate,
    PersonaPatch,
    PersonaResponse,
    PersonaServerItem,
    PersonaSkillSummary,
)
from backend.services.actor import Actor
from backend.services.persona_servers import detach_persona_server as _detach_server
from backend.services.persona_servers import set_persona_server as _set_server
from backend.services.personas import attach_automation_to_persona as _attach_automation
from backend.services.personas import attach_skill_to_persona as _attach_skill
from backend.services.personas import create_persona as _create_persona
from backend.services.personas import delete_persona as _delete_persona
from backend.services.personas import detach_automation_from_persona as _detach_automation
from backend.services.personas import detach_skill_from_persona as _detach_skill
from backend.services.personas import update_persona as _update_persona


class UpdatePersonaInput(PersonaPatch):
    """``PersonaPatch`` plus the target persona id — a tool call gets ONE
    flat arguments object, not a nested one."""

    persona_id: UUID


class DeletePersonaInput(BaseModel):
    persona_id: UUID


class AttachSkillToPersonaInput(BaseModel):
    persona_id: UUID
    skill_id: UUID


class DetachSkillFromPersonaInput(BaseModel):
    persona_id: UUID
    skill_id: UUID


class SetPersonaServerInput(BaseModel):
    persona_id: UUID
    mcp_server_id: UUID
    # Required, null allowed: null = every tool, following the manifest.
    tool_names: list[str] | None


class DetachPersonaServerInput(BaseModel):
    persona_id: UUID
    mcp_server_id: UUID


class AttachAutomationToPersonaInput(BaseModel):
    persona_id: UUID
    blueprint_id: UUID


class DetachAutomationFromPersonaInput(BaseModel):
    persona_id: UUID
    blueprint_id: UUID


@admin_tool(
    name="create_persona",
    mutating=True,
    input_model=PersonaCreate,
    on_success_ui=UiEffect(
        navigate=ADMIN_PAGE_ROUTES[AdminPage.PERSONAS],
        focus=Ref("result.id"),
    ),
    description=(
        "Create a new persona: name (required), description, prompt (the "
        "persona's own system-prompt framing: tone, self-introduction, house "
        "rules), models "
        "(required — the persona's ONE ordered model list, at least one "
        "entry: entry 1 is the first choice, the rest are tried in order "
        "when the earlier ones fail; each entry is "
        '{"model_id": <id>} or {"chain_id": <model chain id>} — a chain '
        "expands to its models in order — at most once each), "
        "check_models (optional — the persona's Answer check list, same entry "
        "shape: the models that review an answer this persona wrote when an "
        "employee clicks the answer check; empty or omitted = the persona "
        "offers no answer check), "
        "enabled (default true), "
        "tool_call_hard_limit (optional, tool calls per answer, 1-100; null "
        "or omitted = off, no limit at all — when set, the answer stops "
        "there and is written from what was gathered), "
        "tool_call_soft_limit (optional, 1-100, below the hard limit when "
        "there is one — after that many tool calls the employee is asked "
        "once whether to continue; null = never ask) and "
        "automation_tool_call_hard_limit (tool calls per automation step "
        "run as this persona, 1-100, default 50; null = off, no limit) and "
        "tool_failure_retry_limit (failed tool calls in a row before the "
        "answer stops, 1-100, default 10 — a success resets the count; "
        "applies with or without a hard limit). In "
        "a conversation with several personas the lowest set hard limit and "
        "the lowest soft limit apply. Creates a "
        "shared persona. Skills and automations are attached "
        "separately, after creation, via attach_skill_to_persona. Nobody "
        "can talk to this persona until a user is connected to it "
        "(connect_user_persona). MUTATING — this call "
        "is blocked until the admin explicitly confirms it in the panel; "
        "if declined, nothing is created."
    ),
)
async def create_persona(args: PersonaCreate, *, actor: Actor) -> PersonaResponse:
    return await _create_persona(actor, args)


@admin_tool(
    name="update_persona",
    mutating=True,
    input_model=UpdatePersonaInput,
    description=(
        "Update an existing persona by id. Only the fields you provide are "
        "changed; omitted fields are left as-is: name, description, prompt, "
        "icon_url, models, check_models, enabled, tool_call_hard_limit, "
        "tool_call_soft_limit, automation_tool_call_hard_limit, "
        "tool_failure_retry_limit (a disabled persona "
        "drops out of every picker and routing). prompt is the persona's own "
        "system-prompt framing (tone, self-introduction, house rules — task "
        "instructions belong on skills); an empty string or null clears it. "
        "models is the whole ordered model list, tried in order — entry 1 is "
        "the first choice (each entry "
        '{"model_id": <id>} or {"chain_id": <model chain id>} — a chain '
        "expands to its models in order; list_model_chains); it replaces "
        "the current list and must have at least one entry. "
        "check_models is the persona's Answer check list (same entry shape; "
        "it replaces the current one, [] clears it and turns the persona's "
        "answer check off — never null). "
        "tool_call_hard_limit is the most tool calls per answer (1-100; the "
        "answer stops there and is written from what was gathered); null "
        "turns it off (no limit at all). "
        "tool_call_soft_limit asks the employee once whether to continue "
        "after that many calls (1-100) — it must be below the (possibly "
        "just-updated) hard limit when there is one; null clears it (never "
        "ask). automation_tool_call_hard_limit is the most tool calls per "
        "automation step run as this persona (1-100); null turns it off. "
        "tool_failure_retry_limit is how many failed tool calls in a row "
        "(1-100, never off) stop the answer. In "
        "a conversation with several personas the lowest set hard limit and "
        "the lowest soft limit apply. MUTATING — "
        "this call is blocked until the admin explicitly confirms it in "
        "the panel; if declined, nothing is changed."
    ),
)
async def update_persona(args: UpdatePersonaInput, *, actor: Actor) -> PersonaResponse:
    patch = PersonaPatch(
        **{
            field_name: getattr(args, field_name)
            for field_name in args.model_fields_set
            if field_name != "persona_id"
        }
    )
    return await _update_persona(actor, args.persona_id, patch)


@admin_tool(
    name="delete_persona",
    mutating=True,
    input_model=DeletePersonaInput,
    description=(
        "Delete a persona by id. Attached shared skills and automations are "
        "unaffected; only the attachments and user connections are removed. "
        "Deleting a persona also deletes the personal skills employees "
        "taught on it and the employees' own automations that belong to it "
        "(the persona's detail shows the count). MUTATING — this "
        "call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is deleted."
    ),
)
async def delete_persona(args: DeletePersonaInput, *, actor: Actor) -> dict[str, object]:
    await _delete_persona(actor, args.persona_id)
    return {"deleted": True, "persona_id": str(args.persona_id)}


@admin_tool(
    name="attach_skill_to_persona",
    mutating=True,
    input_model=AttachSkillToPersonaInput,
    description=(
        "Attach an existing skill (by skill_id) to an existing persona (by "
        "persona_id) — the skill keeps living in the shared library and "
        "can be attached to other personas too. Attaching a skill that is "
        "already attached to this persona is a harmless no-op. An employee's "
        "personal skill is not part of the library and cannot be attached. MUTATING — "
        "this call is blocked until the admin explicitly confirms it in "
        "the panel; if declined, nothing is attached."
    ),
)
async def attach_skill_to_persona(
    args: AttachSkillToPersonaInput, *, actor: Actor
) -> PersonaSkillSummary:
    return await _attach_skill(actor, args.persona_id, args.skill_id)


@admin_tool(
    name="detach_skill_from_persona",
    mutating=True,
    input_model=DetachSkillFromPersonaInput,
    description=(
        "Detach a skill (by skill_id) from a persona (by persona_id) — "
        "removes the attachment only. The skill stays in the shared "
        "library and in any other persona using it. MUTATING — this call "
        "is blocked until the admin explicitly confirms it in the panel; "
        "if declined, nothing is detached."
    ),
)
async def detach_skill_from_persona(
    args: DetachSkillFromPersonaInput, *, actor: Actor
) -> dict[str, object]:
    await _detach_skill(actor, args.persona_id, args.skill_id)
    return {"detached": True, "persona_id": str(args.persona_id), "skill_id": str(args.skill_id)}


@admin_tool(
    name="attach_automation_to_persona",
    mutating=True,
    input_model=AttachAutomationToPersonaInput,
    description=(
        "Attach an existing automation blueprint (by blueprint_id) to an "
        "existing persona (by persona_id) — the blueprint keeps existing "
        "independently and can be attached to other personas too. "
        "Attaching a blueprint that is already attached to this persona is "
        "a harmless no-op. A blueprint's steps run as the persona offering "
        "it, so it can only be attached to a persona that offers each of its "
        "steps' skills — otherwise the call is refused with an error naming "
        "the step and the skill. MUTATING — this call "
        "is blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is attached."
    ),
)
async def attach_automation_to_persona(
    args: AttachAutomationToPersonaInput, *, actor: Actor
) -> PersonaAutomationSummary:
    return await _attach_automation(actor, args.persona_id, args.blueprint_id)


@admin_tool(
    name="detach_automation_from_persona",
    mutating=True,
    input_model=DetachAutomationFromPersonaInput,
    description=(
        "Detach an automation blueprint (by blueprint_id) from a persona "
        "(by persona_id) — removes the attachment only. The blueprint "
        "itself is unaffected and stays runnable by anyone who already has "
        "an instance of it. MUTATING — this call is blocked until the "
        "admin explicitly confirms it in the panel; if declined, nothing "
        "is detached."
    ),
)
async def detach_automation_from_persona(
    args: DetachAutomationFromPersonaInput, *, actor: Actor
) -> dict[str, object]:
    await _detach_automation(actor, args.persona_id, args.blueprint_id)
    return {
        "detached": True,
        "persona_id": str(args.persona_id),
        "blueprint_id": str(args.blueprint_id),
    }


@admin_tool(
    name="set_persona_tool",
    mutating=True,
    input_model=SetPersonaServerInput,
    description=(
        "Attach an MCP server (by mcp_server_id) to a persona (by persona_id), "
        "or replace its attachment. tool_names is required: null attaches "
        "every tool in the server's manifest and follows it (a tool the "
        "server adds later is attached too; the built-in tools server is the "
        "exception: null saves the explicit list of its tools that exist now, "
        "and one added later is not attached); a non-empty list attaches "
        "exactly those tools, each of which must be in the server's current "
        "manifest. An empty list is refused — use detach_persona_tool. "
        "Setting the same tool_names again changes nothing. An attachment is a "
        "live grant: from the next chat turn, every user connected to the "
        "persona may have these tools called on their behalf (narrowed only "
        "by their security profile). MUTATING — this call is blocked until the admin "
        "explicitly confirms it in the panel; if declined, nothing changes."
    ),
)
async def set_persona_tool(args: SetPersonaServerInput, *, actor: Actor) -> PersonaServerItem:
    return await _set_server(actor, args.persona_id, args.mcp_server_id, args.tool_names)


@admin_tool(
    name="detach_persona_tool",
    mutating=True,
    input_model=DetachPersonaServerInput,
    description=(
        "Detach an MCP server (by mcp_server_id) from a persona (by "
        "persona_id) — removes the attachment only; the server itself is "
        "unaffected. MUTATING — this call is blocked until the admin "
        "explicitly confirms it in the panel; if declined, nothing is "
        "detached."
    ),
)
async def detach_persona_tool(args: DetachPersonaServerInput, *, actor: Actor) -> dict[str, object]:
    await _detach_server(actor, args.persona_id, args.mcp_server_id)
    return {
        "detached": True,
        "persona_id": str(args.persona_id),
        "mcp_server_id": str(args.mcp_server_id),
    }
