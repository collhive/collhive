"""Mutating Admin Control tool over the built-in tools.

``update_builtin_tool_settings`` is ``mutating=True``: nothing is written
until the admin approves it in the panel (``wrapper.run_admin_tool``'s confirm
gate). A thin adapter over ``backend.services.builtin_tools``; a refused value
becomes a clean ``error`` result there. Enabling or disabling the built-in
server uses the generic ``enable_mcp_server`` / ``disable_mcp_server`` tools
with the id from ``list_builtin_tools``; attaching it uses the persona tools.
The server and its tools cannot be created, edited or deleted.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import UiEffect, admin_tool
from backend.schemas.builtin_tools import BuiltinToolsResponse
from backend.services.actor import Actor
from backend.services.builtin_tools import update_builtin_tool_settings as _update_service


class UpdateBuiltinToolSettingsInput(BaseModel):
    tool: str
    settings: dict[str, Any]


@admin_tool(
    name="update_builtin_tool_settings",
    mutating=True,
    input_model=UpdateBuiltinToolSettingsInput,
    on_success_ui=UiEffect(navigate=ADMIN_PAGE_ROUTES[AdminPage.BUILTIN_TOOLS]),
    description=(
        "(Tools page, Built-in tab.) "
        "Replace one built-in tool's settings with the whole object given (see "
        "list_builtin_tools for each tool's current settings and their allowed values). "
        "download_file has one setting, max_file_mb: the largest file it hands out, in MB, "
        "an integer from 1 to 64 (default 25), measured on the decoded bytes (an answer can "
        "carry at most 64 MB of files in total). An unknown "
        "tool, an unknown key or an out-of-range value is refused and nothing changes. "
        "To enable or disable the built-in tools server use disable_mcp_server / "
        "enable_mcp_server with the server id from list_builtin_tools. "
        "MUTATING — this call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is changed."
    ),
)
async def update_builtin_tool_settings(
    args: UpdateBuiltinToolSettingsInput, *, actor: Actor
) -> BuiltinToolsResponse:
    return await _update_service(actor, args.tool, args.settings)
