"""Pydantic schemas for the admin Skills API (Skills domain).

Moved out of ``backend/api/admin/skills.py`` (behavior-preserving refactor)
so the shared service layer (``backend.services.skills``) and the REST
adapter — and the Admin Control MCP tools
(``backend/admin_agent/tools/skills.py`` / ``skills_write.py``) — can all
import them without a circular import. Mirrors
``backend/schemas/automations.py``'s ``BlockCreate``/``BlockUpdate``/
``BlockResponse`` shape.

a skill is no longer a 1:1 wrapper around one
``(mcp_server_id, mcp_tool)`` pair — it declares a SET of tools, each with
its own optional ``mutating`` override. ``SkillCreate``/``SkillUpdate`` take
a ``tools: list[DeclaredToolIn]`` instead of the old flat pair;
``SkillResponse`` returns the resolved set as ``tools: list[DeclaredTool]``.
``BulkSkillCreate`` is unaffected — it creates one single-tool skill PER
requested tool name, so its flat ``(mcp_server_id, mcp_tools)`` shape (one
server, many tool names, one skill each) is a different operation entirely
and keeps its own shape.

These schemas are serialised to OpenAPI / TypeScript via the codegen
pipeline: fastapi export-openapi -> packages/types/schema/openapi.json ->
@hey-api/openapi-ts -> packages/types/generated/. Never hand-edit the
generated output — change these Pydantic models instead.

``expects`` (migration 0081's coarse input hint — "a
file", "a date range") is wired here for the first time. It is free text,
optional, no validation — read by nothing at dispatch (that stays true after
this change; only the admin editor and the Admin Control tools read/write
it). ``skills.expects`` is the sole source; nothing caches or derives it.

``instructions`` (the skill's task-only
system prompt, appended to the persona subagent's system prompt when
non-empty — see ``backend.agents.groups.base``) is ``NOT NULL DEFAULT ''``
in the database (migration 0103) — empty is the "not set" state. On
``SkillUpdate`` an omitted field leaves the column untouched and an
explicit ``null`` clears it to ``''`` (never NULL — the column has no NULL
state).

``routing_description`` is gone (migration
0117 — nothing routes to a skill). These models ignore an unknown
key like every other request schema here, EXCEPT that one: a body (or an
Admin Control tool call) still carrying ``routing_description`` is refused
with a 422 naming the field, so a client written against the old API learns
its text is no longer stored instead of losing it silently.

skills have no group, no owner and no
``role_grant_opt_in`` any more. A skill reaches users only through the
personas that offer it (``persona_skills``); ``SkillResponse.personas``
names them. ``SkillCreate.persona_id``/``BulkSkillCreate.persona_id``
optionally attach the new skill(s) to one shared persona at creation.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from backend.schemas.model_settings import ModelListEntry


class DeclaredToolIn(BaseModel):
    """One declared ``(server, tool)`` pair on a create/update request body.

    ``mutating`` is an explicit ADMIN OVERRIDE (never an inference cache —
    see migration 0083's docstring), and the wire distinguishes THREE
    states even though two of them parse to the same Python value:

    - **Omitted** (the key is absent from the JSON body — check with
      ``"mutating" not in self.model_fields_set``): the old create-time
      convenience — ``infer_mutating`` runs ONCE now and the inferred value
      is cached onto the ``skill_tools`` row.
    - **Explicit ``null``**: "no override" — NOT inferred, NOT cached. NULL
      is stored as-is and resolved live via ``infer_mutating`` at dispatch
      time. This is how an admin clears a previously-set override back to
      fail-safe. (Collapsing this into "infer now and cache" would silently
      discard that explicit clear and store a cached value instead,
      defeating the fail-safe the admin picked.)
    - **Explicit ``true``/``false``**: an override that wins outright.

    ``backend.services.skills._build_skill_tool_rows`` is where this
    distinction is applied.
    """

    mcp_server_id: UUID
    mcp_tool: str
    mutating: bool | None = None


class DeclaredTool(BaseModel):
    """One of a skill's declared tools, as returned by the API."""

    id: UUID
    mcp_server_id: UUID
    mcp_tool: str
    mutating: bool | None

    model_config = {"from_attributes": True}


class SkillCreate(BaseModel):
    # display_name is the ONE human "Name" field admins fill in.
    # name (slug) is auto-derived from display_name on create if not supplied.
    # Providing an explicit name is a power-user override; the admin UI never sends it.
    name: str | None = None
    display_name: str
    description: str | None = None
    # the coarse input hint ("a file", "a date range"). Free text, optional,
    # no validation — see migration 0081 / the module docstring.
    expects: str | None = None
    # Task-only system prompt for the subagent when this
    # skill is invoked; empty = no instructions (prompt unchanged).
    instructions: str = ""
    # Optional: attach the new skill to this SHARED persona right away
    # (``persona_skills``). Omitted, the skill sits in the library until a
    # persona attaches it — unreachable until then.
    persona_id: UUID | None = None
    # Per-skill model override: ONE ordered list — models
    # and chains, entry 1 the first choice. Omitted or empty = the offering
    # persona's list.
    models: list[ModelListEntry] = Field(default_factory=list)
    # The declared tool set — zero or more (an empty list is a
    # tool-less, pure-instruction skill that answers from its
    # instructions). A (mcp_server_id, mcp_tool) pair must not repeat
    # within the list (the DB UNIQUE constraint would also catch this, but
    # the service rejects it up front with a clean domain error rather than
    # surfacing an IntegrityError).
    tools: list[DeclaredToolIn]

    @model_validator(mode="before")
    @classmethod
    def _no_routing_description(cls, data: object) -> object:
        return _reject_routing_description(data)

    @model_validator(mode="after")
    def tools_no_duplicate_pairs(self) -> SkillCreate:
        _assert_no_duplicate_pairs(self.tools)
        return self


class SkillUpdate(BaseModel):
    # name is intentionally absent — the slug is immutable after creation.
    display_name: str | None = None
    description: str | None = None
    expects: str | None = None
    # Omitted = unchanged; explicit null clears to ''
    # (see _null_clears_to_empty below — the columns are NOT NULL).
    instructions: str | None = None
    # The override list, written whole; ``[]``/``null``
    # clears it (= the offering persona's list), omitted leaves it.
    models: list[ModelListEntry] | None = None
    # Replaces the ENTIRE declared tool set when provided (omit to leave the
    # existing set untouched — exclude_unset semantics, same as every other
    # field here). When provided, must be pair-unique, exactly like
    # SkillCreate.tools; ``[]`` makes the skill tool-less.
    tools: list[DeclaredToolIn] | None = None

    @field_validator("instructions", mode="before")
    @classmethod
    def _null_clears_to_empty(cls, v: str | None) -> str:
        # Only runs when the key is PRESENT in the body (pydantic never
        # validates an omitted field's default), so an omitted field stays
        # unset (exclude_unset drops it) while an explicit null becomes ''.
        return "" if v is None else v

    @model_validator(mode="before")
    @classmethod
    def _no_routing_description(cls, data: object) -> object:
        return _reject_routing_description(data)

    @model_validator(mode="after")
    def tools_no_duplicate_pairs(self) -> SkillUpdate:
        if self.tools is not None:
            _assert_no_duplicate_pairs(self.tools)
        return self


# The retired field (migration 0117). Refused by name rather
# than ignored like other unknown keys — see the module docstring.
RETIRED_ROUTING_DESCRIPTION = "routing_description"


def _reject_routing_description(data: object) -> object:
    if isinstance(data, dict) and RETIRED_ROUTING_DESCRIPTION in data:
        raise ValueError(
            "routing_description was removed (skills are invoked, never routed "
            "to); put that text in description"
        )
    return data


def _assert_no_duplicate_pairs(tools: list[DeclaredToolIn]) -> None:
    seen: set[tuple[UUID, str]] = set()
    for t in tools:
        key = (t.mcp_server_id, t.mcp_tool)
        if key in seen:
            raise ValueError(
                f"tool {t.mcp_tool!r} on server {t.mcp_server_id} is declared more than once"
            )
        seen.add(key)


class SkillPersonaRef(BaseModel):
    """A shared persona offering a skill (``persona_skills``) — the admin
    Skills list's "Personas" column."""

    id: UUID
    name: str


class SkillResponse(BaseModel):
    id: UUID
    name: str
    display_name: str
    description: str | None
    expects: str | None
    instructions: str
    # The override's ordered model list — models and
    # chains; empty = the offering persona's list.
    models: list[ModelListEntry]
    subagent_model_updated_at: datetime | None
    tools: list[DeclaredTool]
    # The personas offering this skill, in persona creation order. Empty =
    # in the library but reachable by nobody until a persona attaches it.
    personas: list[SkillPersonaRef] = []
    created_at: datetime

    model_config = {"from_attributes": True}


class BulkSkillCreate(BaseModel):
    # Optional: attach every created skill to this SHARED persona.
    persona_id: UUID | None = None
    mcp_server_id: UUID
    mcp_tools: list[str]

    @field_validator("mcp_tools")
    @classmethod
    def tools_not_empty(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("mcp_tools must not be empty")
        return v


class SkippedTool(BaseModel):
    mcp_tool: str
    reason: str


class BulkSkillResult(BaseModel):
    created: list[SkillResponse]
    skipped: list[SkippedTool]
