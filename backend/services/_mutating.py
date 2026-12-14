"""Query helpers for the ``mutating``-flag inference.

Private to ``backend/mcp_client/mutating.py`` — the module ``infer_mutating``/
``reclassify_null_skills_for_server`` live in. Their classification feeds
both the automation autonomy ceiling (``backend/agents/groups/base.py``'s
per-call chokepoint) and the ``retry_read_only`` tool-error policy, both of
which treat ``mutating is not False`` (i.e. ``True`` OR ``None``,
unclassified) as fail-safe — see that module's docstring. Every function
here takes the CALLER's already-open ``db`` and never opens one of its own:
``infer_mutating`` is called both from admin request-scoped services
(``backend/services/skills.py``, ``backend/services/mcp_servers.py``,
``backend/services/local_mcp_servers.py``, each already owning a session via
the ``session()`` seam) and is available to be called mid-turn — opening a
second connection here would be a different session from whichever caller
holds one.

No inference logic lives here — every function is a thin, literal wrapper
around one query, unchanged from what used to live inline in
``backend/mcp_client/mutating.py``. The HTTP-method / MCP-annotation mapping (the
actual classification rules — see that module's docstring) stays there
exactly as before; this module only stops that file from having to import
``sqlalchemy``/``backend.db.models`` itself.

Do NOT add a function here that opens its own session — see
``backend/services/_rbac_enforce.py`` for why that is never safe in a
module reached from a caller's held session.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from backend.db.models.api_wrappers import ApiWrapper
from backend.db.models.configuration import LocalMcpServer, McpServer, SkillTool

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def get_mcp_server(db: AsyncSession, mcp_server_id: object) -> McpServer | None:
    """Wraps the original ``infer_mutating``'s ``db.get(McpServer, ...)``."""
    return await db.get(McpServer, mcp_server_id)


async def get_wrapper_for_server(db: AsyncSession, mcp_server_id: object) -> ApiWrapper | None:
    """Wraps the original ``infer_mutating``'s wrapper-operation lookup."""
    result = await db.execute(select(ApiWrapper).where(ApiWrapper.mcp_server_id == mcp_server_id))
    return result.scalar_one_or_none()


async def get_local_server(db: AsyncSession, mcp_server_id: object) -> LocalMcpServer | None:
    """Wraps the original ``infer_mutating``'s local-server manifest lookup."""
    result = await db.execute(select(LocalMcpServer).where(LocalMcpServer.id == mcp_server_id))
    return result.scalar_one_or_none()


async def unclassified_tools_for_server(db: AsyncSession, server_id: object) -> list[SkillTool]:
    """Wraps ``reclassify_null_skills_for_server``'s NULL-only query.

    the classification lives on ``skill_tools.mutating``
    (the join row), not ``skills.mutating`` (dropped in migration 0083) —
    see that migration's docstring for why.
    """
    result = await db.execute(
        select(SkillTool).where(SkillTool.mcp_server_id == server_id, SkillTool.mutating.is_(None))
    )
    return list(result.scalars().all())
