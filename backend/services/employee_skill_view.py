"""Shared ``Skill`` -> ``EmployeeSkill`` resolution.

Used by BOTH ``backend/services/rbac.py::list_accessible_skills`` (``GET
/api/skills``) and ``backend/services/personal_skills.py`` (create/
update/teachable-tools) — anywhere a caller-reachable ``Skill`` row needs
to become the wire shape with a resolved ``tools[]``/``personal`` (see
``backend.schemas.employee.EmployeeSkill``). Pulled out on its own so the
two call sites can't drift on how a tool's classification badge is
computed.

Batches per-server classification via
``backend.mcp_client.mutating.infer_mutating_for_listing`` (O(1)
statements-per-server shape) — an employee listing of N skills across M
servers costs O(M), not O(sum of declared tools).

**Display-only, not a security decision.** The classification shown here
for a PERSONAL skill's tool mirrors
``backend.agents.groups.base._mutating_for_call``'s strictest-across-the-
granting-declarations resolution as closely as a
services-layer function can — but it is a SEPARATE implementation (services
must not import the agents layer; the dependency runs the other way), not
a shared call. If the two ever disagree, dispatch time
(``_mutating_for_call``, called fresh on every actual tool call) is
authoritative — this module only decides what BADGE to show, never whether
a call is permitted.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.mcp_client.mutating import infer_mutating, infer_mutating_for_listing
from backend.rbac.enforce import (
    check_skill_access,
    denied_tools_by_skill,
    unavailable_tools_by_skill,
)
from backend.schemas.employee import EmployeeSkill, EmployeeSkillTool
from backend.services import _group_subagent
from backend.services._own_automation_steps import automation_counts_by_skill
from backend.services._persona_scope import personal_skill_owners


async def _classification_for_personal_row(
    db: AsyncSession, mcp_server_id: UUID, mcp_tool: str, user_id: UUID
) -> bool | None:
    """Mirrors ``_mutating_for_call``'s strictest-across-granting-
    declarations branch — see this module's docstring for why it's a
    separate implementation rather than a shared call."""
    own = await infer_mutating(db, mcp_server_id, mcp_tool)
    if own is not False:
        return own

    candidates = await _group_subagent.declaring_shared_skills(db, user_id, mcp_server_id, mcp_tool)
    for candidate in candidates:
        if not await check_skill_access(user_id, candidate.id, db):
            continue
        rows = await _group_subagent.declared_tools_for_skill(db, candidate.id)
        row = next(
            (r for r in rows if r.mcp_server_id == mcp_server_id and r.mcp_tool == mcp_tool),
            None,
        )
        if row is not None and row.mutating is not None:
            candidate_value = row.mutating
        else:
            candidate_value = await infer_mutating(db, mcp_server_id, mcp_tool)
        if candidate_value is not False:
            return True
    return False


async def skills_to_employee_skills(
    db: AsyncSession, skills: list[Skill], user_id: UUID
) -> list[EmployeeSkill]:
    """Resolve *skills* (already the caller's reachable set) to
    ``EmployeeSkill`` rows, each with a resolved ``tools[]``.

    **Deterministic order.** ``skills`` arrives with no
    guaranteed order — ``get_accessible_skills``'s underlying query
    (``backend.services._rbac_enforce.all_skills``) carries no
    ``ORDER BY``, so Postgres is free to return rows in any order it finds
    convenient, and that order can change between calls with no code
    change at all. Sorted here, once, for both of this function's callers
    (``GET /api/skills`` and the teachable-tools listing) so they can't
    drift apart: **personal skills first**, then alphabetically by
    ``display_name`` (case-insensitive), then by ``id`` as a final
    tie-break — ``display_name`` carries no uniqueness constraint, so
    without the tie-break two same-named skills would fall back to
    ``sorted``'s stability over an input whose order is exactly what this
    docstring says Postgres may change between calls.
    Personal-first means a just-taught personal skill can never land
    behind the Workforce sidebar's "+ N more" fold under a busy persona
    purely by the luck of an unordered scan — see ARCHITECTURE.md
    §Personal skills.
    """
    if not skills:
        return []

    # A personal skill is one the caller owns
    # (``skills.owner_user_id``).
    owners = await personal_skill_owners(db, [s.id for s in skills])
    personal_ids = {sid for sid, owner in owners.items() if owner == user_id}
    skills = sorted(skills, key=lambda s: (s.id not in personal_ids, s.display_name.lower(), s.id))

    skill_ids = [s.id for s in skills]
    tool_rows_result = await db.execute(select(SkillTool).where(SkillTool.skill_id.in_(skill_ids)))
    # A tool the caller's security profile denies
    # is left out of `tools[]` — never named to a user who cannot reach it —
    # and its skill is marked `restricted`.
    denied = await denied_tools_by_skill(user_id, skill_ids, db)
    # A tool the caller's own credential cannot see (their tool
    # view of a per-user static server) is not offered to the model either,
    # so its skill is `restricted` too — the same marker. Unlike a
    # profile-denied tool it stays in `tools[]`: the view is what the
    # upstream shows this credential today, not a rule, and the personal-
    # skill editor starts its selection from this list.
    unavailable = await unavailable_tools_by_skill(user_id, skill_ids, db)
    tool_rows = [
        row
        for row in tool_rows_result.scalars().all()
        if (row.mcp_server_id, row.mcp_tool) not in denied.get(row.skill_id, frozenset())
    ]

    # Batch-resolve every NON-personal-row's classification per server, up
    # front. A personal skill's own row is NEVER
    # batch-inferred here (it needs the strictest-across-granting branch
    # above, which issues its own queries); its rows are simply excluded
    # from the server/name batch below.
    tool_rows_by_skill: dict[UUID, list[SkillTool]] = {}
    for row in tool_rows:
        tool_rows_by_skill.setdefault(row.skill_id, []).append(row)

    skills_by_id = {s.id: s for s in skills}
    non_personal_rows = [
        row
        for row in tool_rows
        if skills_by_id.get(row.skill_id) is not None and row.skill_id not in personal_ids
    ]
    names_by_server: dict[UUID, set[str]] = {}
    for row in non_personal_rows:
        names_by_server.setdefault(row.mcp_server_id, set()).add(row.mcp_tool)

    servers_by_id: dict[UUID, McpServer] = {}
    if names_by_server:
        servers_result = await db.execute(
            select(McpServer).where(McpServer.id.in_(names_by_server.keys()))
        )
        servers_by_id = {s.id: s for s in servers_result.scalars().all()}

    inferred_by_server: dict[UUID, dict[str, bool | None]] = {}
    for server_id, names in names_by_server.items():
        server = servers_by_id.get(server_id)
        if server is None:
            inferred_by_server[server_id] = dict.fromkeys(names)
            continue
        inferred_by_server[server_id] = await infer_mutating_for_listing(db, server, sorted(names))

    automation_counts = await automation_counts_by_skill(db, user_id, personal_ids)

    out: list[EmployeeSkill] = []
    for skill in skills:
        rows = tool_rows_by_skill.get(skill.id, [])
        tools: list[EmployeeSkillTool] = []
        for row in rows:
            if skill.id in personal_ids:
                resolved = await _classification_for_personal_row(
                    db, row.mcp_server_id, row.mcp_tool, user_id
                )
            elif row.mutating is not None:
                resolved = row.mutating
            else:
                resolved = inferred_by_server.get(row.mcp_server_id, {}).get(row.mcp_tool)
            classification = "read_only" if resolved is False else "read_write"
            tools.append(
                EmployeeSkillTool(
                    mcp_server_id=row.mcp_server_id,
                    mcp_tool=row.mcp_tool,
                    classification=classification,
                )
            )
        out.append(
            EmployeeSkill(
                id=skill.id,
                name=skill.name,
                display_name=skill.display_name,
                description=skill.description,
                expects=skill.expects,
                personal=skill.id in personal_ids,
                automation_count=automation_counts.get(skill.id, 0),
                tools=tools,
                restricted=bool(denied.get(skill.id)) or bool(unavailable.get(skill.id)),
            )
        )
    return out
