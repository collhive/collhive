"""Mutating Admin Control tools over the admin blueprint-AUTHORING domain.

Six ``mutating=True`` tools, each a thin adapter over the write service
(``backend.services.automation_blueprints_admin``) — this module
reimplements NO write logic itself, only translates between the tool-call
shape and the service's ``(actor, ...) -> output`` signature. Mirrors
``backend/admin_agent/tools/automation_blocks_write.py``/``personas_write.py``
exactly. Every call to any of these six tools is routed through
``wrapper.run_admin_tool``'s confirm gate (never invoked directly): a
mutating tool call is BLOCKED until an explicit admin ``approved=True``
decision.

``ServiceError`` subclasses raised by the service are NOT caught here — the
wrapper's step 3 already maps any ``ServiceError`` to a clean ``error``
``AdminToolResult``. A ``GraphValidationFailedError`` (itself a
``ServiceError``) from update/publish/save is re-raised as a
``ValidationError`` carrying its issues' own messages — its bare text ("Graph validation failed with
N issue(s).") would
tell the assistant nothing about which step or skill to fix.

``save_blueprint_graph`` needs the target id alongside the candidate graph
BUT is a single flat tool-call schema — ``SaveBlueprintGraphInput`` is
``AutomationGraphSave`` plus a required ``blueprint_id`` (same shape as
``UpdateAutomationBlockInput``).

Tool descriptions are deliberately MECHANICAL: each
says what the tool does and its required args, and invents no
preserve/clear semantics beyond what the service actually implements.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.schemas.automation_blueprints_admin import (
    BlueprintAdminCreate,
    BlueprintAdminDetail,
    BlueprintAdminPatch,
    BlueprintGraphSave,
)
from backend.services.actor import Actor
from backend.services.automation_blueprints_admin import create_blueprint as _create_blueprint
from backend.services.automation_blueprints_admin import delete_blueprint as _delete_blueprint
from backend.services.automation_blueprints_admin import publish_blueprint as _publish_blueprint
from backend.services.automation_blueprints_admin import (
    save_blueprint_graph as _save_blueprint_graph,
)
from backend.services.automation_blueprints_admin import unpublish_blueprint as _unpublish_blueprint
from backend.services.automation_blueprints_admin import update_blueprint as _update_blueprint
from backend.services.automation_graph import GraphValidationFailedError
from backend.services.errors import ValidationError


def _issues_as_text(exc: GraphValidationFailedError) -> ValidationError:
    """A graph-issue refusal as one readable error: the wrapper surfaces a ``ServiceError``'s text,
    and the bare
    "Graph validation failed with N issue(s)." names nothing — each issue's
    own message names the step (and, for ``persona_does_not_offer_skill``,
    the skill and the persona)."""
    return ValidationError(" ".join(issue.message for issue in exc.issues))


_PERSONA_RUN_NOTE = (
    "Each AI step of a blueprint runs as the persona through which the "
    "employee reaches it, with that persona's attached tools plus the step "
    "skill's, the persona's own model writing the output, so every persona "
    "the blueprint is attached to must offer each step's skill — saving the "
    "graph and publishing are refused otherwise, naming the step and the skill."
)

_NAVIGATE_TO_WORKFLOWS = UiEffect(
    navigate=ADMIN_PAGE_ROUTES[AdminPage.AUTOMATIONS],
    focus=Ref("result.id"),
)


class UpdateBlueprintInput(BlueprintAdminPatch):
    """``BlueprintAdminPatch`` plus the target blueprint id — a tool call
    gets ONE flat arguments object, not a nested one."""

    blueprint_id: UUID


class DeleteBlueprintInput(BaseModel):
    blueprint_id: UUID


class PublishBlueprintInput(BaseModel):
    blueprint_id: UUID


class UnpublishBlueprintInput(BaseModel):
    blueprint_id: UUID


class SaveBlueprintGraphInput(BlueprintGraphSave):
    """``BlueprintGraphSave`` (``AutomationGraphSave`` plus
    ``confirm_trigger_webhook_removal``/``confirm_trigger_webhook_addition``
    — see that schema's own docstring) plus the
    target blueprint id — see the module docstring."""

    blueprint_id: UUID


@admin_tool(
    name="create_blueprint",
    mutating=True,
    input_model=BlueprintAdminCreate,
    on_success_ui=_NAVIGATE_TO_WORKFLOWS,
    description=(
        "Create a new, EMPTY automation blueprint (display_name required) — "
        "published=false, zero steps. Its graph (triggers, conditions, "
        "actions, delivery — 'delivery/chat' only; 'delivery/webhook' is not "
        "yet supported here) is composed afterward via save_blueprint_graph, "
        "and it must be published (publish_blueprint) before any user can "
        "see or enable it. MUTATING — this call is blocked until the admin "
        "explicitly confirms it in the panel; if declined, nothing is "
        "created." + " " + _PERSONA_RUN_NOTE
    ),
)
async def create_blueprint(args: BlueprintAdminCreate, *, actor: Actor) -> BlueprintAdminDetail:
    return await _create_blueprint(actor, args)


@admin_tool(
    name="update_blueprint",
    mutating=True,
    input_model=UpdateBlueprintInput,
    description=(
        "Update an existing automation blueprint's display_name by id. "
        "MUTATING — this call is blocked until the admin explicitly "
        "confirms it in the panel; if declined, nothing is changed."
    ),
)
async def update_blueprint(args: UpdateBlueprintInput, *, actor: Actor) -> BlueprintAdminDetail:
    patch = BlueprintAdminPatch(
        **{
            field_name: getattr(args, field_name)
            for field_name in args.model_fields_set
            if field_name != "blueprint_id"
        }
    )
    return await _update_blueprint(actor, args.blueprint_id, patch)


@admin_tool(
    name="delete_blueprint",
    mutating=True,
    input_model=DeleteBlueprintInput,
    description=(
        "Delete an automation blueprint by id, including its steps/edges/ "
        "condition paths. Blocked (returns an error result, nothing is "
        "deleted) if any user currently has it enabled — they must disable "
        "it first. MUTATING — this call is blocked until the admin "
        "explicitly confirms it in the panel; if declined, nothing is "
        "deleted."
    ),
)
async def delete_blueprint(args: DeleteBlueprintInput, *, actor: Actor) -> dict[str, object]:
    await _delete_blueprint(actor, args.blueprint_id)
    return {"deleted": True, "blueprint_id": str(args.blueprint_id)}


@admin_tool(
    name="publish_blueprint",
    mutating=True,
    input_model=PublishBlueprintInput,
    description=(
        "Publish an automation blueprint by id — makes it visible to every "
        "user on the automations list, so they can enable it. Publishing is "
        "refused (also for an already-published blueprint) while an attached "
        "persona does not offer a step's skill — the error names the step, "
        "the skill and the persona. "
        "Otherwise publishing an already-published blueprint changes nothing. "
        "MUTATING — this call is blocked until the admin "
        "explicitly confirms it in the panel; if declined, nothing changes."
    ),
)
async def publish_blueprint(args: PublishBlueprintInput, *, actor: Actor) -> BlueprintAdminDetail:
    try:
        return await _publish_blueprint(actor, args.blueprint_id)
    except GraphValidationFailedError as exc:
        raise _issues_as_text(exc) from exc


@admin_tool(
    name="unpublish_blueprint",
    mutating=True,
    input_model=UnpublishBlueprintInput,
    description=(
        "Unpublish an automation blueprint by id — hidden from anyone who "
        "has not already enabled it (no NEW user can enable it). Does NOT "
        "disable or otherwise affect anyone who already has it enabled — "
        "their automation keeps running exactly as before, and they keep "
        "seeing it on their own automations list marked as no longer "
        "offered. Unpublishing an already-unpublished blueprint is a "
        "harmless no-op. MUTATING — this call is blocked until the admin "
        "explicitly confirms it in the panel; if declined, nothing changes."
    ),
)
async def unpublish_blueprint(
    args: UnpublishBlueprintInput, *, actor: Actor
) -> BlueprintAdminDetail:
    return await _unpublish_blueprint(actor, args.blueprint_id)


@admin_tool(
    name="save_blueprint_graph",
    mutating=True,
    input_model=SaveBlueprintGraphInput,
    on_success_ui=_NAVIGATE_TO_WORKFLOWS,
    description=(
        "Save the WHOLE graph (steps, edges, condition paths) of an "
        "existing automation blueprint by blueprint_id — replaces the "
        "stored graph with exactly what you send: a step whose id matches "
        "an existing one is updated in place, an unrecognized id is "
        "inserted as a new step, and a stored step whose id is missing from "
        "your payload is deleted. version must equal the blueprint's "
        "current updated_at (from the last get_blueprint/save_blueprint_graph "
        "result) or the save is rejected — reload and retry. A "
        "'delivery/webhook' step is rejected — admin blueprints support "
        "'delivery/chat' only today. Removing a 'trigger/webhook' step while "
        "any user has this blueprint enabled is rejected (it would silently "
        "revoke their inbound webhook URL) unless "
        "confirm_trigger_webhook_removal is set to true in this SAME call. "
        "Adding a NEW 'trigger/webhook' step while any user has this "
        "blueprint enabled is likewise rejected (they would get no row at "
        "all and could never trigger it) unless "
        "confirm_trigger_webhook_addition is set to true in this SAME call "
        "— when confirmed, a credential row is created for each existing "
        "user; that user retrieves a usable secret for it via their own "
        "POST .../instance/webhook/rotate call, no delete-instance + "
        "re-enable needed. Changing the params of a step that already exists clears every "
        "enabler's tool approvals for that step (they see 'Needs tool approval' until "
        "they approve again); steps left as they are keep theirs. "
        "MUTATING — this call is blocked until the "
        "admin explicitly confirms it in the panel; if declined, nothing "
        "is saved. " + _PERSONA_RUN_NOTE
    ),
)
async def save_blueprint_graph(
    args: SaveBlueprintGraphInput, *, actor: Actor
) -> BlueprintAdminDetail:
    body = BlueprintGraphSave(
        steps=args.steps,
        edges=args.edges,
        paths=args.paths,
        version=args.version,
        confirm_trigger_webhook_removal=args.confirm_trigger_webhook_removal,
        confirm_trigger_webhook_addition=args.confirm_trigger_webhook_addition,
    )
    try:
        return await _save_blueprint_graph(actor, args.blueprint_id, body)
    except GraphValidationFailedError as exc:
        raise _issues_as_text(exc) from exc
