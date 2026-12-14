"""Query helpers for resolving a server's tool metadata.

Private to ``backend/mcp_client/tool_resolver.py`` — the module ``resolve_server_tools``
lives in. It is called both from admin request-scoped services
(``backend/services/skills.py``, ``backend/services/mcp_servers.py``, each
already owning a session via the ``session()`` seam) and
subagent tool-dispatch loop (``backend/agents/groups/base.py``, on the turn's
own already-open session). Every function here takes the CALLER's ``db`` and
never opens one of its own — see ``backend/services/_group_subagent.py``'s
docstring for why the dispatch-loop caller in particular must not gain a
second connection.

No branching/formatting logic lives here — every function is a thin, literal
wrapper around one query, unchanged from what used to live inline in
``backend/mcp_client/tool_resolver.py``. The per-kind manifest-shaping (native_mcp /
wrapper / local / environment — see that module's docstring) stays there exactly as
before; this module only stops that file from having to import
``sqlalchemy``/``backend.db.models`` itself.

Do NOT add a function here that opens its own session.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

from backend.db.models.api_wrappers import ApiWrapper
from backend.db.models.configuration import LocalMcpServer
from backend.db.models.environments import EnvironmentTool, ExecutionEnvironment

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def get_wrapper_for_server(db: AsyncSession, server_id: UUID) -> ApiWrapper | None:
    """Wraps the original ``resolve_server_tools``'s wrapper-operations lookup."""
    result = await db.execute(select(ApiWrapper).where(ApiWrapper.mcp_server_id == server_id))
    return result.scalar_one_or_none()


async def get_local_server(db: AsyncSession, server_id: UUID) -> LocalMcpServer | None:
    """Wraps the original ``resolve_server_tools``'s local declared-manifest lookup."""
    result = await db.execute(select(LocalMcpServer).where(LocalMcpServer.id == server_id))
    return result.scalar_one_or_none()


async def get_environment_definition(
    db: AsyncSession, server_id: UUID
) -> tuple[ExecutionEnvironment, list[EnvironmentTool]] | None:
    """An environment server's sidecar row and its declared tools, by
    position — ``None`` when the sidecar is missing."""
    environment = await db.get(ExecutionEnvironment, server_id)
    if environment is None:
        return None
    result = await db.execute(
        select(EnvironmentTool)
        .where(EnvironmentTool.environment_id == server_id)
        .order_by(EnvironmentTool.position)
    )
    return environment, list(result.scalars().all())


async def get_service_published_tools(db: AsyncSession, server_id: UUID) -> list | None:
    """The tools of a service server's PUBLISHED revision - ``[]``
    while nothing is published, ``None`` when the sidecar is missing."""
    # Imported here: ``service_revisions`` is the owner of the published-revision
    # rule, and this module stays a set of thin wrappers around queries.
    from backend.services import service_revisions

    return await service_revisions.published_tools(db, server_id)
