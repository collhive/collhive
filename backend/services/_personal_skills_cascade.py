"""Personal skills never block a server delete (re-keyed onto home personas).

Three admin delete guards enumerate the skills that block deleting a server
by naming them in a 409 (``delete_mcp_server``, ``delete_local_mcp_server``,
the API-wrapper delete). Naming a PERSONAL skill there would expose an
employee's private skill slug in an admin-facing error, and make the server
permanently undeletable: the "blocker" is hidden from every admin surface by
design, so an admin could neither see nor move it.

Decision (maintainer): a personal skill is never a reason a
server delete is blocked, and it is never enumerated.
``cascade_or_raise_on_personal_skills_for_server`` is the single place that
enforces this: *message_fn* is handed ONLY the shared subset, so a personal
skill's name literally cannot reach the 409 message no matter how a call
site is written.

A skill is personal when ``skills.owner_user_id`` is set
(``backend.services._persona_scope``). A personal skill's tools are declared PER-TOOL in
``skill_tools`` and may span more than one server, so a server delete
removes only that server's ``skill_tools`` rows and the skill survives
with whatever tools remain — none at all when that server was its only
source of tools. A skill with no tools is valid (it
answers from its description, tool-less), so it stays on its
home persona; only its owner deletes it (before
it, such a skill was deleted whole as "dead weight"). Trimmed to zero
tools, it IS a tool-less skill — it declares none any more, so its run
gets the plain tool-less rules, not the "tools unavailable" one (a
deliberate choice; the owner sees the empty tool list).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from uuid import UUID

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models.configuration import Skill, SkillTool
from backend.services._persona_scope import personal_skill_owners
from backend.services.errors import ConflictError

logger = logging.getLogger(__name__)


async def cascade_or_raise_on_personal_skills_for_server(
    db: AsyncSession,
    server_id: UUID,
    blocking_skills: Sequence[Skill],
    *,
    message_fn: Callable[[list[Skill]], str],
) -> None:
    """*blocking_skills* is the set of skills declaring at least one tool on
    *server_id* (computed by the caller). Any SHARED skill in that set
    raises ``ConflictError(message_fn(shared))``, naming only shared skills.

    For every PERSONAL blocker, only its ``skill_tools`` rows for
    *server_id* are deleted. The skill itself always survives — with its
    tools on other servers, or tool-less if *server_id* was its only
    source of tools (valid) — and stays
    on its home persona.

    Logged once at INFO with counts and the owning user ids — never the
    skill names/slugs. Does NOT commit; the caller's own commit covers this
    in the same transaction as its own delete.
    """
    owners = await personal_skill_owners(db, [s.id for s in blocking_skills])
    shared = [s for s in blocking_skills if s.id not in owners]
    if shared:
        raise ConflictError(message_fn(shared))

    personal = [s for s in blocking_skills if s.id in owners]
    if not personal:
        return

    await db.execute(
        delete(SkillTool).where(
            SkillTool.skill_id.in_([s.id for s in personal]),
            SkillTool.mcp_server_id == server_id,
        )
    )

    logger.info(
        "personal skill(s) lost their tools on a deleted server",
        extra={
            "server_id": str(server_id),
            "trimmed_count": len(personal),
            "trimmed_skill_ids": [str(s.id) for s in personal],
            "owner_user_ids": sorted({str(owners[s.id]) for s in personal}),
        },
    )
