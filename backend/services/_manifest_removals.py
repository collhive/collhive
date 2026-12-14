"""Which tools a manifest refresh removed while something still uses them.

A refresh replaces ``mcp_servers.capability_manifest`` whole. When the new
manifest drops a tool that a shared skill declares (``skill_tools``) or a
security profile names (``security_profile_tools``, either effect), the
refresh still happens — this module only reports it, so the admin who
pressed Refresh (``backend.services.mcp_servers.refresh_manifest``) sees a
warning, and the background refresher's write
(``backend.services.mcp_servers.write_refreshed_manifest``) and the
dispatch-time live refresh (``PersonaSubagent._ensure_tool_in_manifest``)
each log one WARNING (``warn_removed_tools_in_use``). Both compute it
here and nowhere else.

A deny entry counts as a use: ``backend.rbac.profile_rules`` reports a deny
entry whose tool left the manifest as an ``unresolvable_deny`` warning
("the profile may now be weaker than intended"), so the admin should hear
about it at refresh time just as for an allow entry, which stops allowing
anything.

Personal skills (``skills.owner_user_id`` set — ``_persona_scope``'s
``skill_is_shared`` is the admin library's own filter) are never listed:
they are hidden from every admin surface.

``shared_skills_declaring`` — which shared skills declare which of a
server's tools — is the one query for that question: the removal report
above and the admin tool listing's "Used by"
(``backend.services.mcp_servers.list_mcp_server_tools``) both call it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

from backend.db.models.configuration import Skill, SkillTool
from backend.db.models.security_profiles import SecurityProfile, SecurityProfileTool
from backend.mcp_client.manifest import manifest_tool_names
from backend.schemas.mcp_servers import (
    RemovedToolInUse,
    RemovedToolProfileRef,
    ToolSkillRef,
)
from backend.services._persona_scope import skill_is_shared

if TYPE_CHECKING:
    from collections.abc import Collection

    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


async def shared_skills_declaring(
    db: AsyncSession, server_id: UUID, tools: Collection[str]
) -> dict[str, list[ToolSkillRef]]:
    """``{tool: [shared skill, ...]}`` for each of *tools* on *server_id* that
    a shared skill declares (``skill_tools``); a tool no shared skill
    declares is absent. Skills are sorted by display name. One query for
    the whole collection, on the caller's session; none when *tools* is
    empty.
    """
    if not tools:
        return {}
    rows = (
        await db.execute(
            select(SkillTool.mcp_tool, Skill.id, Skill.display_name)
            .join(Skill, Skill.id == SkillTool.skill_id)
            .where(
                SkillTool.mcp_server_id == server_id,
                SkillTool.mcp_tool.in_(set(tools)),
                skill_is_shared(),
            )
            .order_by(Skill.display_name, Skill.id)
        )
    ).all()
    by_tool: dict[str, list[ToolSkillRef]] = {}
    for tool, skill_id, display_name in rows:
        by_tool.setdefault(tool, []).append(
            ToolSkillRef(skill_id=skill_id, display_name=display_name)
        )
    return by_tool


async def removed_tools_in_use(
    db: AsyncSession,
    server_id: UUID,
    previous_manifest: dict | None,
    new_manifest: dict | None,
) -> list[RemovedToolInUse]:
    """One entry per tool in *previous_manifest*, absent from *new_manifest*,
    that a shared skill declares or a security profile names on *server_id*.

    Empty on a first fetch (*previous_manifest* is ``None``) and when nothing
    in use was removed. Sorted by tool name; skills by display name and
    profiles by name within each entry.
    """
    if previous_manifest is None:
        return []
    removed = manifest_tool_names(previous_manifest) - manifest_tool_names(new_manifest)
    if not removed:
        return []

    skills_by_tool = await shared_skills_declaring(db, server_id, removed)
    profile_rows = (
        await db.execute(
            select(
                SecurityProfileTool.mcp_tool,
                SecurityProfile.id,
                SecurityProfile.name,
                SecurityProfileTool.effect,
            )
            .join(SecurityProfile, SecurityProfile.id == SecurityProfileTool.profile_id)
            .where(
                SecurityProfileTool.mcp_server_id == server_id,
                SecurityProfileTool.mcp_tool.in_(removed),
            )
            .order_by(SecurityProfile.name, SecurityProfile.id)
        )
    ).all()

    by_tool: dict[str, RemovedToolInUse] = {}

    def _entry(tool: str) -> RemovedToolInUse:
        return by_tool.setdefault(tool, RemovedToolInUse(mcp_tool=tool))

    for tool, skills in skills_by_tool.items():
        _entry(tool).skills.extend(skills)
    for tool, profile_id, name, effect in profile_rows:
        _entry(tool).profiles.append(
            RemovedToolProfileRef(profile_id=profile_id, name=name, effect=effect)
        )
    return [by_tool[tool] for tool in sorted(by_tool)]


def describe_removed_tools_in_use(removed: list[RemovedToolInUse]) -> str:
    """One line naming each removed tool and what uses it — for a log record."""
    parts = []
    for entry in removed:
        uses = [f"skill {s.display_name!r}" for s in entry.skills]
        uses += [f"profile {p.name!r} ({p.effect})" for p in entry.profiles]
        parts.append(f"{entry.mcp_tool!r} (used by {', '.join(uses)})")
    return "; ".join(parts)


def warn_removed_tools_in_use(server_label: str, removed: list[RemovedToolInUse]) -> None:
    """Log ONE WARNING naming *removed* for *server_label*; nothing when empty.

    The one format both unattended writers use: the background refresher
    (``mcp_servers.write_refreshed_manifest``) and the dispatch-time live
    refresh (``PersonaSubagent._ensure_tool_in_manifest``).
    """
    if removed:
        logger.warning(
            "Manifest refresh for %s removed tools still in use: %s",
            server_label,
            describe_removed_tools_in_use(removed),
        )


async def warn_if_removed_tools_in_use(
    db: AsyncSession,
    server_id: UUID,
    server_label: str,
    previous_manifest: dict | None,
    new_manifest: dict | None,
) -> None:
    """``removed_tools_in_use`` + ``warn_removed_tools_in_use``, never raising.

    For the dispatch-time live refresh, which runs on a chat or automation
    turn's own session: the query runs inside a SAVEPOINT, so if it raises
    the savepoint is rolled back (the caller's transaction stays usable),
    one WARNING says the check failed, and the caller carries on exactly as
    it would have without the report — writing the manifest it fetched.
    """
    try:
        async with db.begin_nested():
            removed = await removed_tools_in_use(db, server_id, previous_manifest, new_manifest)
    except Exception:
        logger.warning(
            "Could not check the manifest refresh for %s for removed tools still in use",
            server_label,
            exc_info=True,
        )
        return
    warn_removed_tools_in_use(server_label, removed)
