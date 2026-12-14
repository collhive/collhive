"""Pydantic schemas for the employee-authored personal-skills surface ("Teach a skill").

Deliberately SEPARATE from ``backend/schemas/skills.py`` (the admin Skills
domain): the wire shapes here are narrower on purpose — no ``name`` (the
slug is always auto-derived from ``display_name``, mirroring
``create_skill``'s own convenience path), and no per-tool ``mutating``
override (an employee cannot set one; classification is always resolved
live — see ``backend.agents.groups.base._mutating_for_call``'s
branch). A personal skill lives on the persona it was taught on (see
``backend.services.personal_skills``).

``PersonalSkillToolIn`` deliberately carries only ``(mcp_server_id,
mcp_tool)`` — never a ``mutating`` field like ``DeclaredToolIn`` does — for
exactly that reason.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, model_validator


class PersonalSkillToolIn(BaseModel):
    mcp_server_id: UUID
    mcp_tool: str


def _assert_no_duplicate_pairs(tools: list[PersonalSkillToolIn]) -> None:
    seen: set[tuple[UUID, str]] = set()
    for t in tools:
        key = (t.mcp_server_id, t.mcp_tool)
        if key in seen:
            raise ValueError(
                f"tool {t.mcp_tool!r} on server {t.mcp_server_id} is declared more than once"
            )
        seen.add(key)


class PersonalSkillCreate(BaseModel):
    display_name: str
    description: str | None = None
    expects: str | None = None
    # The persona this skill is taught ON (the Workforce card the employee
    # started on) — its home persona: the skill is listed under
    # it and reached only while the caller reaches it. It must be a persona
    # the caller currently reaches, or the service answers 404.
    persona_id: UUID
    # Zero or more (an empty list is a tool-less skill that
    # answers from its description, always allowed); every pair must be one
    # the home persona attaches and the caller's profile allows — checked in the service, not here
    # (needs DB state).
    tools: list[PersonalSkillToolIn]

    @model_validator(mode="after")
    def tools_no_duplicate_pairs(self) -> PersonalSkillCreate:
        _assert_no_duplicate_pairs(self.tools)
        return self


class PersonalSkillUpdate(BaseModel):
    """Partial update. ``exclude_unset`` semantics, mirroring
    ``SkillUpdate``: an omitted field is untouched. ``persona_id`` is
    deliberately absent — a personal skill stays on the persona it was
    taught on."""

    display_name: str | None = None
    description: str | None = None
    expects: str | None = None
    # Replaces the ENTIRE declared tool set when provided, exactly like
    # SkillUpdate.tools.
    tools: list[PersonalSkillToolIn] | None = None

    @model_validator(mode="after")
    def tools_no_duplicate_pairs(self) -> PersonalSkillUpdate:
        if self.tools is not None:
            _assert_no_duplicate_pairs(self.tools)
        return self


class TeachableTool(BaseModel):
    mcp_server_id: UUID
    mcp_tool: str
    classification: str  # "read_only" | "read_write" — see EmployeeSkillTool


class TeachableServer(BaseModel):
    """One checklist group backing ``GET /api/skills/teachable-tools``:
    the tools a persona attaches that the
    caller's profile allows, grouped per attached MCP server."""

    mcp_server_id: UUID
    display_name: str
    tools: list[TeachableTool]
