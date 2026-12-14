"""Read-only Admin Control tools over the Skills domain.

Mirrors ``backend/admin_agent/tools/automation_blocks.py`` — the Skills
domain's read tools. Both tools call the shared service layer
(``backend/services/skills.py``) — never reimplement admin logic — and are
``mutating=False``, so the confirm-gate in ``wrapper.run_admin_tool`` is a
no-op for them in practice.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.skills import SkillResponse
from backend.services.actor import Actor
from backend.services.skills import get_skill as _get_skill_service
from backend.services.skills import list_skills as _list_skills_service


class ListSkillsInput(BaseModel):
    persona_id: UUID | None = None


class GetSkillInput(BaseModel):
    skill_id: UUID


@admin_tool(
    name="list_skills",
    mutating=False,
    input_model=ListSkillsInput,
    description=(
        "List library skills (id, name, display name, the personas offering "
        "each, "
        "'expects' — a coarse free-text hint of what input the skill needs, "
        "e.g. 'a file' or 'a date range' — 'instructions' (the skill's "
        "task-only system prompt), "
        "the model override (models: the ordered list, each entry "
        '{"model_id": …} or {"chain_id": …}, entry 1 the first choice; '
        "empty = the persona's list), "
        "and the declared set of MCP "
        "tools each skill can dispatch, each with its own server/tool and "
        "optional mutating override). Optionally filter to the skills one "
        "persona offers (persona_id). "
        "Read-only."
    ),
)
async def list_skills(args: ListSkillsInput, *, actor: Actor) -> list[SkillResponse]:
    return await _list_skills_service(args.persona_id)


@admin_tool(
    name="get_skill",
    mutating=False,
    input_model=GetSkillInput,
    description=("Get full details of one skill by its id. Read-only."),
)
async def get_skill(args: GetSkillInput, *, actor: Actor) -> SkillResponse:
    return await _get_skill_service(args.skill_id)
