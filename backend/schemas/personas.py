"""Pydantic schemas for the admin Personas API.

Service functions and the REST adapter (and the Admin Control MCP tools,
``backend/admin_agent/tools/personas.py`` / ``personas_write.py``) all
import these without a circular import.

Scope note: these shapes serve admin authoring and display. The persona is the routing container
and its
``persona_skills`` attachments govern access, for the users connected to it
(``connected_user_count``; the connections themselves are edited from the
Users page — ``backend/services/user_personas.py``). The legacy read-only
``access`` roles list and the list row's ``role_count``/``role_names`` went
with persona grants.

These schemas are serialised to OpenAPI / TypeScript via the codegen
pipeline: fastapi export-openapi -> packages/types/schema/openapi.json ->
@hey-api/openapi-ts -> packages/types/generated/. Never hand-edit the
generated output — change these Pydantic models instead.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from backend.constants import (
    DEFAULT_AUTOMATION_TOOL_CALL_HARD_LIMIT,
    DEFAULT_TOOL_FAILURE_RETRY_LIMIT,
)
from backend.schemas.model_settings import ModelListEntry, ModelSettingError


class PersonaCreate(BaseModel):
    """Create body: name, description, its
    ordered model list. Nothing else — skills/automations are attached
    after creation from the shared library, and users are connected from
    the Users page. Every persona is shared; an employee's own skills are
    taught onto one of these personas."""

    name: str
    description: str | None = None
    # The persona's own system-prompt framing — tone, self-introduction,
    # house rules. Task instructions belong to
    # skills (``skills.instructions``). ``""`` = not set.
    prompt: str = ""
    icon_url: str | None = None
    # The persona's model setting: ONE ordered list —
    # each entry a model or a chain; entry 1 is the first choice — validated
    # by ``backend.services.model_settings``. Required, and at least one
    # entry (a persona always needs a model: every skill it offers without
    # an override runs on it) — an empty list is a 422 ``empty_list``.
    models: list[ModelListEntry]
    # The persona's Answer check list: the models that review an answer this persona
    # wrote, same entry shape as ``models``. Optional and MAY be empty: empty means the
    # persona offers no answer check (there is no workspace-wide fallback).
    check_models: list[ModelListEntry] = []
    enabled: bool = True
    # Tool calls per answer — the optional hard limit
    # (null = off = unlimited, the default; else 1..100), the optional soft
    # limit (null = never ask; else 1..100, and below the hard one when set)
    # and the hard limit of an automation AI step run as this persona (null =
    # off; default 50). Checked by `backend.services.personas` (a 422
    # `ToolCallLimitError`).
    tool_call_hard_limit: int | None = None
    tool_call_soft_limit: int | None = None
    automation_tool_call_hard_limit: int | None = DEFAULT_AUTOMATION_TOOL_CALL_HARD_LIMIT
    # Failed tool calls in a row before the answer stops (1..100,
    # required, never off; default 10).
    tool_failure_retry_limit: int = DEFAULT_TOOL_FAILURE_RETRY_LIMIT


class PersonaPatch(BaseModel):
    name: str | None = None
    description: str | None = None
    # An explicit ``"prompt": null`` clears it (stored as ``""``,
    # the column is NOT NULL) — same effect as sending ``""``.
    prompt: str | None = None
    icon_url: str | None = None
    # The ordered model list, written whole: a list
    # replaces the current one, omitted leaves it. `| None` here is only so
    # the field CAN be omitted (exclude_unset): an explicit `"models": null`
    # is rejected by update_persona() with a ValidationError, and `[]` is a
    # 422 ``empty_list`` — a persona always needs a model (every skill it
    # offers without an override runs on it).
    models: list[ModelListEntry] | None = None
    # The Answer check list, written whole like ``models``; ``[]`` clears it (no check is
    # offered). An explicit ``null`` is rejected (400): send ``[]`` to clear.
    check_models: list[ModelListEntry] | None = None
    # A disabled persona drops out of every picker, routing
    # choice set and access check. An explicit null is rejected.
    enabled: bool | None = None
    # Tool calls per answer. An explicit null clears the
    # limit: the hard limits to off (unlimited), the soft limit to never ask;
    # an OMITTED key leaves it. The hard and soft limits are checked on their
    # EFFECTIVE post-patch values (soft < hard when a hard one is set), so a
    # patch of one is checked against the stored other.
    tool_call_hard_limit: int | None = None
    tool_call_soft_limit: int | None = None
    automation_tool_call_hard_limit: int | None = None
    # An explicit null is rejected (400): the failure limit is never off.
    tool_failure_retry_limit: int | None = None


class PersonaListItem(BaseModel):
    """One row of ``GET /api/admin/personas`` — list rail shape ("N skills · M automations")."""

    id: UUID
    name: str
    description: str | None
    # Carried on the list row too, so the inline Edit
    # panel (PersonaEditForm) needs no separate detail fetch.
    prompt: str
    icon_url: str | None
    # The ordered model list — models and chains; entry
    # 1 is the first choice.
    models: list[ModelListEntry]
    # The Answer check list (empty = the persona offers no answer check).
    check_models: list[ModelListEntry]
    # The persona's own ``enabled`` flag (the backing group's
    # before it) — the Users page's connect picker offers enabled shared
    # personas only, the same set the employee picker can show.
    enabled: bool
    # Tool calls per answer — carried on the list row so
    # the inline "Models" panel (PersonaModelsForm) needs no detail fetch.
    tool_call_hard_limit: int | None = None
    tool_call_soft_limit: int | None = None
    automation_tool_call_hard_limit: int | None = None
    tool_failure_retry_limit: int = DEFAULT_TOOL_FAILURE_RETRY_LIMIT
    skill_count: int
    automation_count: int
    # MCP servers attached to this persona
    # (``persona_servers``), disabled servers included.
    server_count: int = 0
    # Users connected to this persona (``user_personas``),
    # excluding the dev-bypass seed user while DEV_AUTH_BYPASS is off.
    connected_user_count: int
    # Employees' OWN automations that belong to this persona —
    # what deleting it deletes with it. A number only (never owners or names);
    # backs the delete confirmation's "N employee automations".
    employee_automation_count: int = 0
    created_at: datetime

    model_config = {"from_attributes": True}


class PersonaSkillSummary(BaseModel):
    """One attached-skill row in the persona detail view.

    ``mutating`` is the skill's PERSONA-LEVEL resolved classification —
    fail-safe collapsed across every declared tool (``False`` only when
    EVERY declared tool resolves read-only; ``True`` if any tool resolves
    mutating OR stays unclassified) — see
    ``backend/services/personas.py::_resolve_skill_classification``. This
    is a coarser signal than the skill editor's own per-tool badges
    (``SkillMutatingBadge``/``declaredTools.ts``); it exists to drive the
    single read-only/read-write badge drawn per skill ROW, not per tool.

    ``also_in`` names the OTHER personas (not this one) that also have this
    skill attached via ``persona_skills`` — the "also in Finance" marker.
    """

    id: UUID
    display_name: str
    tool_count: int
    server_names: list[str]
    mutating: bool
    also_in: list[str]


class PersonaAutomationSummary(BaseModel):
    """One attached-automation-blueprint row in the persona detail view
    (``persona_automations``).

    ``published``/``instance_count`` mirror the admin blueprint list's own
    fields (``BlueprintAdminListItem``) — a persona-attached blueprint that
    is not yet published, or has zero enablers, is still shown (attachment
    is independent of publish state), just visibly not-yet-live.
    """

    id: UUID
    display_name: str
    published: bool
    instance_count: int


class PersonaResponse(BaseModel):
    """Full persona detail (``GET /api/admin/personas/{id}``), and the
    return shape of create/update."""

    id: UUID
    name: str
    description: str | None
    prompt: str
    icon_url: str | None
    # The ordered model list — models and chains; entry
    # 1 is the first choice.
    models: list[ModelListEntry]
    # The Answer check list (empty = the persona offers no answer check).
    check_models: list[ModelListEntry]
    enabled: bool
    # Tool calls per answer (see PersonaCreate).
    tool_call_hard_limit: int | None = None
    tool_call_soft_limit: int | None = None
    automation_tool_call_hard_limit: int | None = None
    tool_failure_retry_limit: int = DEFAULT_TOOL_FAILURE_RETRY_LIMIT
    created_at: datetime
    updated_at: datetime
    connected_user_count: int
    # MCP servers attached (``persona_servers``).
    server_count: int = 0
    # See PersonaListItem.employee_automation_count.
    employee_automation_count: int = 0
    skills: list[PersonaSkillSummary]
    automations: list[PersonaAutomationSummary]

    model_config = {"from_attributes": True}


#: Why a persona's tool-call limits were refused — the client
#: maps a refusal by this code, never by its text.
ToolCallLimitErrorCode = Literal[
    "hard_limit_out_of_range",
    "automation_limit_out_of_range",
    "failure_limit_out_of_range",
    "soft_limit_out_of_range",
    "soft_limit_not_below_hard",
]


class ToolCallLimitError(BaseModel):
    """A refused tool-call limit — the 422 ``detail`` of the
    persona create/update APIs, shaped like ``ModelSettingError``: ``field``
    names the persona field the refusal is about (``tool_call_hard_limit``,
    ``tool_call_soft_limit``, ``automation_tool_call_hard_limit`` or
    ``tool_failure_retry_limit``) so the
    Models panel shows it under the right input; ``message`` is the sentence
    for a human (and the Admin Assistant's refusal text)."""

    code: ToolCallLimitErrorCode
    field: Literal[
        "tool_call_hard_limit",
        "tool_call_soft_limit",
        "automation_tool_call_hard_limit",
        "tool_failure_retry_limit",
    ]
    message: str


class PersonaRefusalResponse(BaseModel):
    """The full 422 body of the persona create/update routes (FastAPI wraps
    it in ``detail``): a refused model setting or a refused
    tool-call limit — told apart by ``code``."""

    detail: ModelSettingError | ToolCallLimitError


#: ``responses=`` for the persona create/update routes.
PERSONA_REFUSAL_RESPONSES: dict[int | str, dict[str, object]] = {
    422: {
        "model": PersonaRefusalResponse,
        "description": "A model setting or a tool-call limit was refused.",
    }
}


class PersonaAttachSkillRequest(BaseModel):
    skill_id: UUID


class PersonaAttachableSkill(BaseModel):
    """One row of ``GET /api/admin/personas/{id}/attachable-skills`` — the
    full shared-library skill catalog, resolved relative to ONE persona for
    the attach-skills panel: search-by-skill-or-tool, tool-tag
    chips, the read-only/read-write badge, ``attached`` (dims + disables
    the row for this persona), and ``other_personas`` (the "used by
    Finance" / "also in Finance" marker — every OTHER persona that also has
    this skill attached, excluding the one this listing is scoped to).
    """

    id: UUID
    display_name: str
    tool_count: int
    server_names: list[str]
    tool_names: list[str]
    mutating: bool
    attached: bool
    other_personas: list[str]


class PersonaServerItem(BaseModel):
    """One MCP server attached to a persona (``persona_servers``) — a row of ``GET
    /api/admin/personas/{id}/servers`` and
    the return shape of ``PUT /api/admin/personas/{id}/servers/{server_id}``.

    ``tool_names`` is what is stored: ``None`` = every tool the server's
    manifest publishes, following the manifest; a list = exactly those
    names. ``manifest_tool_names`` is the server's CURRENT manifest (sorted);
    ``effective_tool_names`` what the attachment reaches today — the whole
    manifest for ``None``, the stored list intersected with the manifest
    otherwise (a name that left the manifest is not offered). ``enabled`` is
    the server's own flag: a disabled server may stay attached and reaches
    nothing until it is enabled again. ``display_name`` is its label (the
    server has no other name)."""

    mcp_server_id: UUID
    display_name: str
    kind: str
    enabled: bool
    credential_scope: str
    tool_names: list[str] | None
    manifest_tool_names: list[str]
    effective_tool_names: list[str]


class PersonaServerSetRequest(BaseModel):
    """Body of ``PUT /api/admin/personas/{id}/servers/{server_id}`` — attach
    the server or replace its attachment. ``tool_names`` is required (an
    explicit ``null`` = all tools, following the manifest): an omitted field
    never widens an attachment silently. A list must be non-empty and name
    only tools in the server's current manifest (422 otherwise)."""

    tool_names: list[str] | None


class PersonaAttachableServer(BaseModel):
    """One row of ``GET /api/admin/personas/{id}/attachable-servers`` — an
    ENABLED server not yet attached to the persona, for the "Servers &
    tools" panel: search by name or tool, the per-user scope badge, and the
    manifest's tool count and names (sorted)."""

    mcp_server_id: UUID
    display_name: str
    kind: str
    credential_scope: str
    tool_count: int
    tool_names: list[str]


class UserPersonaConnection(BaseModel):
    """One persona a user is connected to (``user_personas``)
    — a row of ``GET /api/admin/users/{id}/personas`` and the
    return shape of ``POST /api/admin/users/{id}/personas/{persona_id}``.

    ``enabled`` is the persona's own flag: a connection to a
    disabled persona stays listed (so it can be disconnected) but the
    employee picker does not show it.
    """

    persona_id: UUID
    name: str
    description: str | None
    icon_url: str | None
    enabled: bool
    connected_at: datetime
