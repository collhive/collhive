"""Mutating Admin Control tools over the Skills domain.

Three ``mutating=True`` tools, each a thin adapter over the write service
(``backend.services.skills``) — this module reimplements NO write logic
itself, only translates between the tool-call shape and the service's
``(actor, input) -> output`` signature. Mirrors
``backend/admin_agent/tools/automation_blocks_write.py`` exactly. Every call
to any of these three tools is routed through ``wrapper.run_admin_tool``'s
confirm gate (never invoked directly): a mutating tool call is BLOCKED until
an explicit admin ``approved=True`` decision, whether that comes from a
``confirm_cb`` round-trip (the WS transport,
``backend.api.admin.agent_ws``) or (non-interactive callers only)
``confirmed=True`` passed directly.

``ServiceError`` subclasses raised by the service (``NotFoundError`` /
``ConflictError`` / ``ValidationError``) are NOT caught here — the wrapper's
step 3 already maps any ``ServiceError`` to a clean ``error``
``AdminToolResult``, so catching it again here would be redundant.

Input models
------------
``create_skill`` reuses ``SkillCreate`` directly (identical shape to the
REST body) — no adapter needed.

``update_skill`` needs the target id alongside the partial patch BUT is a
single flat tool-call schema (an LLM-facing tool call gets ONE arguments
object, not a nested one) — ``UpdateSkillInput`` is ``SkillUpdate`` plus a
required ``skill_id``. The handler splits the two back apart using
``args.model_fields_set`` (Pydantic tracks exactly which fields were
supplied at validation time, independent of default values) so the
``SkillUpdate`` handed to the service preserves the same "only these fields
change" partial-update semantics as an ``exclude_unset=True`` REST PATCH —
a field the model didn't mention is genuinely untouched, not reset to its
default.

``delete_skill`` needs only the target id.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.schemas.skills import SkillCreate, SkillResponse, SkillUpdate
from backend.services.actor import Actor
from backend.services.skills import create_skill as _create_skill
from backend.services.skills import delete_skill as _delete_skill
from backend.services.skills import update_skill as _update_skill


class UpdateSkillInput(SkillUpdate):
    """``SkillUpdate`` plus the target skill id — see the module docstring."""

    skill_id: UUID


class DeleteSkillInput(BaseModel):
    skill_id: UUID


@admin_tool(
    name="create_skill",
    mutating=True,
    input_model=SkillCreate,
    on_success_ui=UiEffect(
        navigate=ADMIN_PAGE_ROUTES[AdminPage.SKILLS],
        focus=Ref("result.id"),
    ),
    description=(
        "Create a new skill — declares a set of one or more MCP (server, tool) "
        "pairs (each with an optional mutating override) in the skill "
        "library. Optionally pass persona_id to attach it to that persona "
        "right away — otherwise nobody can use it until a persona offers it "
        "(attach_skill_to_persona). Optionally set 'expects', a coarse "
        "free-text hint of what input the skill needs (e.g. 'a file' or 'a "
        "date range') — not a schema, just a prompt for what's missing. "
        "Optionally set 'instructions' — the skill's task-only system prompt "
        "(what the assistant should do when this skill is invoked; no "
        "persona framing); it defaults to empty. 'description' is what "
        "employees read when they pick the skill with '/' (skills are "
        "invoked by employees, never routed to). "
        "MUTATING — this call is blocked "
        "until the admin explicitly confirms it in the panel; if declined, "
        "the skill is NOT created. Use when the admin asks to create/add a "
        "new skill."
    ),
)
async def create_skill(args: SkillCreate, *, actor: Actor) -> SkillResponse:
    return await _create_skill(actor, args)


@admin_tool(
    name="update_skill",
    mutating=True,
    input_model=UpdateSkillInput,
    description=(
        "Update an existing skill by id. Only the fields you provide are "
        "changed; omitted fields are left as-is. Providing 'tools' REPLACES "
        "the skill's entire declared tool set, not just adds to it — to add "
        "or remove one tool, pass the FULL desired set, not a delta. "
        "ALWAYS include an explicit 'mutating' value on EVERY entry — "
        "never omit the key, for a new declaration or a kept one (the "
        "admin's own editor never omits it either). For a tool you are "
        "keeping unchanged, get its current value first (via "
        "list_skills/get_skill if you don't already have it) and repeat "
        "that EXACT value — true, false, OR null, whichever it already "
        "is — in that entry; echoing an existing null is correct and "
        "expected, not a reset. Send an explicit true/false to set (or, "
        "repeated unchanged, keep) an override that wins outright. Send "
        "'mutating': null on a tool's entry in any of three cases: it is "
        "a genuinely NEW declaration (not already on this skill — this "
        "matches the admin editor's own default for a freshly declared "
        "tool, which has no override control of its own); its EXISTING "
        "value is already null (echoing it, per above — most tools "
        "declared through the admin editor are in this state); or the "
        "admin specifically asked to reset that tool's classification "
        "back to fail-safe. Never invent null for a tool whose existing "
        "value is true or false — that destroys an admin-set override. A "
        "value is resolved fresh at each dispatch rather than cached, but "
        "is not necessarily permanent — a later change to the tool's own "
        "manifest can reclassify it. Leaving a tool's entry OUT of the "
        "array entirely deletes that declaration — never do this to a "
        "tool you mean to keep. "
        "'expects' is a coarse free-text hint of what input the skill needs "
        "(e.g. 'a file' or 'a date range') — not a schema. "
        "'instructions' is the skill's task-only system prompt (what to do "
        "when it is invoked); send null to clear it. "
        "'models' is the skill's model override: the WHOLE ordered model list "
        '(each entry {"model_id": <id>} or '
        '{"chain_id": <model chain id>}, entry 1 the first choice; it '
        "replaces the current list, [] or null clears it and the skill "
        "uses its persona's list). set_model_setting does "
        "the same for any model setting. "
        "MUTATING — this call is blocked until the admin explicitly "
        "confirms it in the panel; if declined, nothing is changed."
    ),
)
async def update_skill(args: UpdateSkillInput, *, actor: Actor) -> SkillResponse:
    patch = SkillUpdate(
        **{
            field_name: getattr(args, field_name)
            for field_name in args.model_fields_set
            if field_name != "skill_id"
        }
    )
    return await _update_skill(actor, args.skill_id, patch)


@admin_tool(
    name="delete_skill",
    mutating=True,
    input_model=DeleteSkillInput,
    description=(
        "Delete a skill by id (also removes any role grants/denials for it). "
        "MUTATING — this call is blocked until the admin explicitly confirms "
        "it in the panel; if declined, nothing is deleted."
    ),
)
async def delete_skill(args: DeleteSkillInput, *, actor: Actor) -> dict[str, object]:
    await _delete_skill(actor, args.skill_id)
    return {"deleted": True, "skill_id": str(args.skill_id)}
