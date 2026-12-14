"""Read-only Admin Control tools over the admin blueprint-AUTHORING domain.

Mirrors ``backend/admin_agent/tools/personas.py`` — all three tools call the
shared service layer (``backend/services/automation_blueprints_admin.py``)
— never reimplement admin logic — and are ``mutating=False``, so the
confirm-gate in ``wrapper.run_admin_tool`` is a no-op for them in practice.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.automation_blueprints_admin import BlueprintAdminDetail, BlueprintAdminListItem
from backend.schemas.automations import AutomationGraphSave, GraphValidateResponse
from backend.services.actor import Actor
from backend.services.automation_blueprints_admin import get_blueprint as _get_blueprint_service
from backend.services.automation_blueprints_admin import list_blueprints as _list_blueprints_service
from backend.services.automation_blueprints_admin import (
    validate_blueprint_graph as _validate_blueprint_graph_service,
)


class ListBlueprintsInput(BaseModel):
    """No parameters — lists every admin blueprint, published or not."""


class GetBlueprintInput(BaseModel):
    blueprint_id: UUID


class ValidateBlueprintGraphInput(AutomationGraphSave):
    """``AutomationGraphSave`` (the candidate graph) plus the target
     blueprint id — a tool call gets ONE flat arguments object, not a nested
     one. Same shape as ``save_blueprint_graph``'s own body, minus the two
     webhook confirm flags — a read-only validate never writes anything, so
     there is nothing for those flags to gate.

     ``version`` overrides the inherited (required) field to be optional
    the tool description already says it is IGNORED
     by the service (no optimistic-concurrency check, nothing is written),
     so an LLM caller that omits it — the natural thing to do for a field
     documented as ignored — must not fail input validation before the
     graph is ever validated. ``None`` is substituted with a throwaway
     timestamp before the call, never forwarded as ``None``."""

    blueprint_id: UUID
    version: datetime | None = None


@admin_tool(
    name="list_blueprints",
    mutating=False,
    input_model=ListBlueprintsInput,
    description=(
        "List every admin-authored automation blueprint (id, display_name, "
        "published, persona_skill_readiness, and how many users currently "
        "have it enabled). Includes EVERY blueprint regardless of publish "
        "state — this is the AUTHOR's view, unlike the employee-facing list, "
        "which shows a blueprint only if it is published OR the caller "
        "already has it enabled. Every AI step runs as the persona through "
        "which the employee reaches the blueprint, so persona_skill_readiness "
        "says whether every persona it is attached to offers each "
        "library_skill step's skill (ready: true) or not (issues: one per "
        "persona that does not offer a step's skill, naming the persona, the "
        "step and the skill — an employee reaching the blueprint through that "
        "persona has every run refused until it is fixed). To fix an issue, "
        "attach the skill to the persona (attach_skill_to_persona) or detach "
        "the blueprint from it (detach_automation_from_persona). "
        "'writes' is true when some AI step could call a tool that makes changes (call "
        "get_blueprint for which). Read-only."
    ),
)
async def list_blueprints(
    args: ListBlueprintsInput, *, actor: Actor
) -> list[BlueprintAdminListItem]:
    return await _list_blueprints_service()


@admin_tool(
    name="get_blueprint",
    mutating=False,
    input_model=GetBlueprintInput,
    description=(
        "Get full details of one admin automation blueprint by its id — its "
        "published state, instance count, and its full graph (steps, edges, "
        "condition paths). Each step's blocked_write_tools lists the tools it could call "
        "that make changes (the step skill's declared tools, and each tool of every "
        "persona the blueprint is attached to, with that persona's name): there is no "
        "admin approval - each employee who enables the blueprint approves them for "
        "their own instance, and editing a step clears every enabler's approvals of it "
        "(they see 'Needs tool approval'). Read-only."
    ),
)
async def get_blueprint(args: GetBlueprintInput, *, actor: Actor) -> BlueprintAdminDetail:
    return await _get_blueprint_service(args.blueprint_id)


@admin_tool(
    name="validate_blueprint_graph",
    mutating=False,
    input_model=ValidateBlueprintGraphInput,
    description=(
        "Check whether a candidate graph (steps, edges, condition paths) "
        "would save cleanly for an existing blueprint (by blueprint_id) — "
        "WITHOUT saving it. Returns the exact same field-addressable issue "
        "list save_blueprint_graph would reject with for this same payload "
        "(each naming its offending step_id/edge/path_id where "
        "applicable), or an empty list if it would save cleanly right now. "
        "version is optional and IGNORED here — no optimistic-concurrency "
        "check, nothing is ever written; omit it freely. Use "
        "this to check a candidate graph before calling "
        "save_blueprint_graph, rather than discovering the issues only "
        "when the save itself is rejected. Read-only."
    ),
)
async def validate_blueprint_graph(
    args: ValidateBlueprintGraphInput, *, actor: Actor
) -> GraphValidateResponse:
    # version is documented as ignored by the service (see the input
    # model's docstring) — a throwaway "now" stands in for an omitted
    # value so AutomationGraphSave's own required field is always satisfied.
    body = AutomationGraphSave(
        steps=args.steps,
        edges=args.edges,
        paths=args.paths,
        version=args.version or datetime.now(UTC),
    )
    return await _validate_blueprint_graph_service(args.blueprint_id, body)
