"""API models for the Built-in tools tab."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field


class BuiltinToolResponse(BaseModel):
    """One built-in tool as the admin sees it."""

    name: str
    description: str
    read_only: bool
    #: Shared personas that attach this tool (the whole server, or naming it).
    persona_count: int = 0
    #: The tool's settings with defaults applied; ``{}`` for a tool with none.
    settings: dict[str, Any] = Field(default_factory=dict)
    #: JSON Schema of the settings (limits included); ``None`` for a tool with none.
    settings_schema: dict[str, Any] | None = None


class AlwaysOnToolResponse(BaseModel):
    """A tool the Built-in tab lists but an admin cannot attach or configure:
    it is offered automatically (``read_more``)."""

    name: str
    description: str
    #: When it is offered, as the tab shows it.
    availability: str
    #: JSON Schema of the tool's input, exactly what the model sees.
    input_schema: dict[str, Any] = Field(default_factory=dict)


class BuiltinToolsResponse(BaseModel):
    """The built-in server and its tools."""

    server_id: UUID
    display_name: str
    #: Whether the built-in server is enabled (enable/disable go through the
    #: generic ``/api/admin/tools/mcp-servers/{server_id}/enable|disable``).
    enabled: bool
    tools: list[BuiltinToolResponse]
    #: Always-on tools: listed for information, no settings, never attached to
    #: a persona or named in a security profile.
    always_on_tools: list[AlwaysOnToolResponse] = Field(default_factory=list)


class BuiltinToolSettingsUpdate(BaseModel):
    """``PUT /api/admin/tools/built-in/{tool}/settings``: the tool's whole
    settings object (validated against its own model; unknown keys refused)."""

    settings: dict[str, Any]
