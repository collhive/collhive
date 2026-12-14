"""Read-only Admin Control tool over the built-in tools.

A thin adapter over ``backend.services.builtin_tools`` — never reimplementing
admin logic — and ``mutating=False``, so the confirm gate does not apply.
"""

from __future__ import annotations

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.builtin_tools import BuiltinToolsResponse
from backend.services.actor import Actor
from backend.services.builtin_tools import list_builtin_tools as _list_service


class ListBuiltinToolsInput(BaseModel):
    """No parameters — lists the built-in tools."""


@admin_tool(
    name="list_builtin_tools",
    mutating=False,
    input_model=ListBuiltinToolsInput,
    description=(
        "(Tools page, Built-in tab.) "
        "List the built-in tools: tools that ship with the product and run inside it "
        "(for example download_file, which hands the user a file to download), exposed as "
        "ONE built-in tools server. Returns the server (its id — the MCP server id "
        "personas attach —, name and whether it is enabled) and for each tool its name, "
        "description, whether it is read-only, how many personas attach it (persona_count; "
        "a tool is available to a persona only once the server is attached to it), its "
        "current settings and the settings' JSON Schema (limits included). The server is "
        "enabled by default and attached to no persona. Read-only."
    ),
)
async def list_builtin_tools(args: ListBuiltinToolsInput, *, actor: Actor) -> BuiltinToolsResponse:
    return await _list_service()
