"""Mutating Admin Control tool: a tool's own "Ask before running".

``set_tool_ask_mode`` is ``mutating=True``: nothing is written until the admin
approves it in the panel (``wrapper.run_admin_tool``'s confirm gate). A thin
adapter over ``backend.services.tool_confirm.set_tool_ask_mode`` - the same
function the REST route calls, so both paths write identical rows and identical
``tool_ask_mode_changed`` audit rows. Works for a tool of any kind of server (MCP,
local, wrapper, environment, service, built-in); the workspace default is
``update_system_config``'s ``ask_before_tool``.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.mcp_servers import ToolAskModeOut
from backend.services.actor import Actor
from backend.services.tool_confirm import set_tool_ask_mode as _set_service


class SetToolAskModeInput(BaseModel):
    server_id: UUID
    tool: str
    mode: Literal["default", "ask", "dont_ask"]


@admin_tool(
    name="set_tool_ask_mode",
    mutating=True,
    input_model=SetToolAskModeInput,
    description=(
        "(Tools page, a server's tool list.) Set one tool's own \"Ask before running\": "
        '"ask" = before the tool runs in employee chat the employee must Approve or '
        'Decline a card, "dont_ask" = it never asks, "default" = it follows the '
        "workspace setting ask_before_tool (see update_system_config). It applies to "
        "every persona that attaches the tool and works for every kind of server "
        "(MCP, local, API wrapper, execution environment, service, built-in). "
        "server_id and tool come from list_mcp_server_tools (each tool's ask_mode, "
        "asks and destructive say where it stands now). A tool the server does not "
        "list now is refused. Automations are unaffected for admin blueprints (read-only "
        "steps never ask); an employee's own automation step may run a tool that asks "
        "only if its owner approved it for that step. "
        "MUTATING - this call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is changed."
    ),
)
async def set_tool_ask_mode(args: SetToolAskModeInput, *, actor: Actor) -> ToolAskModeOut:
    previous, mode = await _set_service(actor, args.server_id, args.tool, args.mode)
    return ToolAskModeOut(
        mcp_server_id=args.server_id, tool=args.tool, previous=previous, mode=mode
    )
