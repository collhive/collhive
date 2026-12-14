"""A user's "don't ask again" tool grants - API shapes.

Shared by ``/api/me/tool-ask-grants`` (the employee's own list) and
``/api/admin/users/{id}/tool-ask-grants`` through
``backend.services.tool_ask_grants``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

#: Why a grant is inactive: an admin set the tool to Ask, or the effective profile forbids it.
InactiveReason = Literal["admin_ask", "profile"]


class ToolAskGrantOut(BaseModel):
    """One grant: the tool (its server's display name and the tool's name) the
    employee chose "approve and don't ask again" for. ``active`` is false while
    the employee's effective security profile forbids the choice or an admin set
    the tool to Ask: the grant is kept but ignored, and the card comes back for
    that tool."""

    id: UUID
    mcp_server_id: UUID
    server_name: str
    mcp_tool: str
    created_at: datetime
    active: bool = True
    inactive_reason: InactiveReason | None = None
