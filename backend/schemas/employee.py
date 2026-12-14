"""Transfer shapes for the employee-facing skills/personas reads.

⚠️ ``EmployeeSkill`` is deliberately NOT the response model
``backend/api/employee.py`` declares on its route. The route class is named
``SkillResponse``, which collides with the admin schema of the same name —
so FastAPI emits it into OpenAPI under a module-path-suffixed component name
(``backend__api__employee__SkillResponse``), and the generated TypeScript
type carries that name. Moving the class here would silently rename the
generated type. Instead the route model *subclasses* this one (identical
fields, so the emitted JSON schema is unchanged), and the service layer
returns this — keeping ORM rows from crossing the service boundary.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from backend.constants import ENVIRONMENT_ATTACHMENT_MAX_BYTES


class EmployeeSkillTool(BaseModel):
    """One of a skill's declared tools, as surfaced to the employee
    — never the admin ``DeclaredTool`` shape
    (no raw ``mutating: bool | None`` override), since an employee should
    never see an unresolved tri-state: ``classification`` is always the
    RESOLVED (override-or-inferred) value, fail-safe the same way
    ``apps/admin``'s ``declaredTools.ts::resolveClassification`` /
    ``classificationLabel`` are — only an explicit read-only resolution
    reads ``"read_only"``; ``True`` or a still-unclassified ``None`` both
    read as ``"read_write"``.
    """

    mcp_server_id: UUID
    mcp_tool: str
    classification: Literal["read_only", "read_write"]


class EmployeeSkill(BaseModel):
    id: UUID
    name: str
    display_name: str
    description: str | None
    # The admin-authored "what this skill needs from the caller" hint (set
    # on `skills.expects`) — surfaced to the employee chat sidebar
    # as the "load a skill" prompt-for-input
    # line. None when the admin never set one; the sidebar renders no hint
    # in that case rather than a blank line.
    expects: str | None = None
    # The skill's `instructions` are deliberately NOT exposed
    # here — they are the subagent's system prompt, not employee-facing copy.
    # The caller's connected, enabled personas that offer this skill (issue
    # `persona_skills` governs), in picker order. The
    # Workforce panel lists a skill under every persona here; the employee
    # invokes it (`/`) in a conversation that selected one of them.
    persona_ids: list[UUID] = []
    # True iff this is the caller's OWN personal skill —
    # owned by the caller (``skills.owner_user_id``), living on
    # one home persona. Always False for a shared library skill. A personal
    # skill only ever appears in ITS OWNER's own `GET /api/skills` response.
    personal: bool = False
    # For the caller's own PERSONAL skill: how many of
    # their own automations have a step running it — the delete confirmation
    # warns "Used by N of your automations". 0 for a shared skill and for a
    # skill no automation uses.
    automation_count: int = 0
    # The skill's declared tools, resolved to the caller's-eye classification
    # — backs the "Tools it may use" checklist on both the
    # sidebar and the teach-a-skill composer. Empty for a skill with
    # zero declared tools — a valid, tool-less skill (one
    # can also be left tool-less when the server holding its only tools is
    # deleted).
    tools: list[EmployeeSkillTool] = []
    # True when at least one of this skill's tools is not offered to the
    # caller, for either of two causes. (1) the
    # caller's security profile denies it (its server or the tool itself) —
    # such a tool is absent from `tools` above, never offered to the model
    # and refused at the chokepoint. (2) it sits on a per-user
    # static server and the caller's own credential cannot see it (their
    # tool view) — such a tool STAYS in `tools` (the view is what the
    # upstream shows that credential today, not a rule) and is not offered
    # to the model, but it is no gate: nothing refuses it at the chokepoint.
    # The skill is still listed and invocable either way; one whose every
    # tool is unavailable still runs, tool-less.
    restricted: bool = False

    model_config = {"from_attributes": True}


class EmployeePersonaAutomation(BaseModel):
    """One of the CALLER'S OWN automation instances attached to a persona
    via ``persona_automations`` — backs
    the Workforce sidebar's per-persona "Running" sub-list.

    Only automations the caller has actually enabled appear here — a
    blueprint attached to this persona that the caller never enabled is not
    "running" for them and is omitted (see
    ``backend.services.employee_personas.list_accessible_personas``).
    Resolved from the caller's OWN ``automation_instances`` row, never from
    an author-scoped blueprint list — the blueprint a persona attaches to
    may be an ADMIN blueprint (``automations.user_id IS NULL``, published or
    not) the caller merely enabled, not one they authored.

    ``id`` is the caller's own ``automation_instances.id`` (matches
    ``AutomationOut.instance_id``) — the id a click-through to the
    automations destination will eventually need, not the shared
    blueprint id.

    ``next_run_at`` is the earliest non-null ``next_run_at`` across the
    instance's own trigger step(s) (mirrors ``AutomationRow.tsx``'s
    ``earliestTriggerNextRun`` on the frontend) — ``None`` whenever the
    automation isn't actively due to run again (disabled, not
    status='active', event-driven/webhook-only, or genuinely unscheduled).
    The sidebar shows a schedule time only when this is set AND both
    ``enabled`` and ``status == 'active'`` hold; every other combination
    renders as "paused" — a deliberate two-state simplification of the
    four-value ``AutomationStatus`` lifecycle for this compact row (see
    ``UX.md``'s "Chat — Workforce sidebar: Running (its Deliveries section)").
    """

    id: UUID
    needs_tool_approval: bool = Field(
        default=False,
        description=(
            "True when a step of this OWN automation has a tool needing its "
            "owner's approval (it writes, or asks) that is not approved - the persona card's "
            "Automations row shows 'Needs tool approval'. False for an admin-blueprint "
            "instance, and while the workspace does not allow automations to write."
        ),
    )
    blueprint_id: UUID = Field(
        description=(
            "The attached automation's own "
            "blueprint id (`automations.id`, == `AutomationOut.blueprint_id`/"
            "`.id`) — the instance-scoped routes "
            "(`/api/automations/blueprints/{blueprint_id}/instance...`) are "
            "keyed by this, not by `id` above (the caller's instance id). "
            "Added so a click-through from the Workforce sidebar's Running "
            "row can open the automation without a second round "
            "trip to resolve which blueprint this instance belongs to."
        )
    )
    display_name: str
    next_run_at: datetime | None = None
    enabled: bool
    status: str
    run_log_conversation_id: UUID | None = Field(
        default=None,
        description=(
            "The automation's run log - its read-only monitoring "
            "conversation (`automation_instances.conversation_id`) - when one "
            'exists. The persona card lists it as the "Run log" row under '
            "this automation and the automation's page links to it; it is no "
            "longer a row of Recent conversations."
        ),
    )


class EmployeePersonaTool(BaseModel):
    """One tool a persona attaches, as the Workforce sidebar lists it.
    ``restricted`` — the caller's security
    profile denies it, or their own per-user tool view does not show
    it — means the persona's run is not offered it for this caller."""

    name: str
    description: str | None = None
    restricted: bool = False


class EmployeePersonaServer(BaseModel):
    """One MCP server a persona attaches, with the tools that attachment
    reaches today (``tool_names`` NULL: every tool the server's manifest
    publishes; a list: those still in it)."""

    mcp_server_id: UUID
    display_name: str
    tools: list[EmployeePersonaTool] = []


class EmployeePersona(BaseModel):
    """One persona the caller may select for conversation routing. The
    rule is the caller's CONNECTIONS only: a persona the caller is connected
    to (``user_personas``) and that is enabled.

    ``skill_count`` is the number of enabled skills this persona offers the
    caller (``persona_skills``) — the skills the employee can invoke in a
    conversation that selects it (skills are invoked, no
    longer routed to). ``servers`` lists the tools the persona itself
    attaches.

    ``automations`` is the caller's own subset of
    this persona's ``persona_automations`` attachments — see
    ``EmployeePersonaAutomation``. Empty (not an error) when nothing
    attaches an automation to this persona or when the caller
    hasn't enabled any of what's attached.
    """

    id: UUID
    name: str
    description: str | None
    icon_url: str | None
    skill_count: int
    automations: list[EmployeePersonaAutomation] = []
    # The tools this persona's own run
    # works with, by server (``persona_servers``) — see
    # ``EmployeePersonaServer``. Its skills (``GET /api/skills`` with this
    # persona in ``persona_ids``) are what the employee can invoke on top.
    servers: list[EmployeePersonaServer] = []
    # The persona attaches an execution environment, so a
    # conversation that selects it accepts sandbox-only files (any media
    # type, up to `sandbox_file_max_bytes` each; the server decides).
    attaches_environment: bool = False
    # The persona attaches an environment OR a service (a tool that
    # can take the conversation's files), so a conversation that selects it
    # accepts sandbox-only files on its first turn too. `attaches_environment`
    # stays the environment-only chip.
    attaches_file_tools: bool = False
    sandbox_file_max_bytes: int = ENVIRONMENT_ATTACHMENT_MAX_BYTES

    model_config = {"from_attributes": True}


class EmployeePersonaHistoryRun(BaseModel):
    """One row of ``GET /api/personas/{id}/history``'s ``runs`` list
    — the caller's own ``automation_runs``,
    newest first, of the caller's own instances of blueprints attached to
    this persona via ``persona_automations``. Backs the
    expanded Workforce persona card's "Recent runs" list.

    ``automation_id`` is the BLUEPRINT id (``automations.id`` /
    ``AutomationInstance.blueprint_id``, matching
    ``EmployeePersonaAutomation.blueprint_id``'s own convention) — the id
    the instance-scoped ``/blueprints/{id}/instance*`` surface and
    the automation view are keyed by, not the caller's own
    ``automation_instances.id``.

    ``conversation_id`` mirrors ``AutomationRunOut.conversation_id``
    exactly (same resolution: the MOST RECENT ``automation_run_deliveries``
    row for this run, or ``None`` if the run produced no chat delivery) —
    a click on this row opens that delivery thread when set, else the
    instance view (``/blueprints/{automation_id}/instance``).
    """

    id: UUID
    automation_id: UUID
    display_name: str
    status: str
    started_at: datetime
    finished_at: datetime | None = None
    conversation_id: UUID | None = None
    # AI steps of the run that ended on the model's output limit.
    cut_off_steps: int = 0


class EmployeePersonaHistory(BaseModel):
    """``GET /api/personas/{id}/history`` response — recent runs of the caller's own instances of
    blueprints
    attached to the persona and of their own automations on it,
    ownership-scoped. ``limit`` is the rows PER AUTOMATION
    (a distinct delivery thread, or a run that left none; default 3), not a
    total (``EMPLOYEE_PERSONA_HISTORY_DEFAULT_LIMIT``/``_MAX_LIMIT``).
    ``[]`` when there are none. The persona's recent conversations are no
    longer here: the sidebar's conversation groups carry them
    (``GET /api/conversations/groups``).
    """

    runs: list[EmployeePersonaHistoryRun] = []
