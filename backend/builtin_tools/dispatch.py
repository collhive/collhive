"""Built-in tool dispatch: the in-process end of the tool-call chokepoint.

Called by ``backend/agents/groups/base.py::_dispatch_tool_call`` for a tool of
the ``kind='builtin'`` server, AFTER every access, profile, budget and
repeat-call check passed — a built-in tool goes through the same chokepoint,
the same ``check_tool_access`` and the same audit rows as an MCP tool; only
the transport at the end differs (a function call, no MCP transport, no
OAuth, no identity proxy). Settings are read on the TURN's session (a second
connection inside the dispatch loop is not allowed). A refusal is a
``ModelRetry``: the chokepoint records it as the call's error and the model
reads the sentence.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic_ai import ModelRetry

from backend.agents.automation_ctx import automation_ceiling_ctx, automation_step_ctx
from backend.builtin_tools.base import BuiltinToolContext
from backend.builtin_tools.errors import BuiltinToolError
from backend.builtin_tools.registry import get_spec
from backend.environments.context import turn_output_collector
from backend.services import builtin_tools as builtin_tools_service

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def dispatch_builtin_tool(
    db: AsyncSession,
    tool: str,
    arguments: dict[str, Any],
    *,
    user_id: UUID,
    persona_id: UUID | None = None,
) -> dict[str, Any]:
    spec = get_spec(tool)
    if spec is None:
        raise ModelRetry(f"{tool!r} is not a built-in tool.")
    settings = (
        await builtin_tools_service.get_settings(db, spec.name)
        if spec.settings_model is not None
        else None
    )
    ctx = BuiltinToolContext(
        user_id=user_id,
        settings=settings,
        collector=turn_output_collector.get(),
        persona_id=persona_id,
        in_automation=automation_ceiling_ctx.get() is not None
        or automation_step_ctx.get() is not None,
    )
    if spec.commits_turn_first and db.in_transaction():
        # The handler's services open their own sessions: never with the
        # turn's transaction open (the lesson, as for environments).
        await db.commit()
    try:
        return await spec.handler(ctx, arguments)
    except BuiltinToolError as exc:
        raise ModelRetry(str(exc)) from exc
