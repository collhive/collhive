"""Query helper for wrapper-backed MCP tool dispatch.

Private to ``backend/api_wrappers/runtime.py`` — the module
``dispatch_wrapper_tool`` lives in, on the turn's own already-open ``db``
session (the subagent tool-dispatch loop's wrapper-transport branch,
``backend/agents/groups/base.py``). Takes the CALLER's ``db`` and never
opens one of its own — this runs mid-turn, and opening a second connection
here would add a connection per wrapper-backed tool call. Mirrors
``backend/services/_tool_resolver.py``'s established shape for the same
dispatch path.

No branching/dispatch logic lives here — the single function is a thin,
literal wrapper around one query, unchanged from what used to live inline
in ``backend/api_wrappers/runtime.py``. The transport dispatch, token
refresh, and error mapping stay there exactly as before; this module only
stops that file from having to import ``sqlalchemy``/``backend.db.models``
itself.

Do NOT add a function here that opens its own session.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

from backend.db.models.api_wrappers import ApiWrapper

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def get_wrapper_for_mcp_server(db: AsyncSession, mcp_server_id: UUID) -> ApiWrapper | None:
    """Wraps the original ``dispatch_wrapper_tool``'s wrapper lookup."""
    result = await db.execute(select(ApiWrapper).where(ApiWrapper.mcp_server_id == mcp_server_id))
    return result.scalar_one_or_none()
