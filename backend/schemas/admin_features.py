"""Which optional parts of CollHive this build offers, for Studio."""

from __future__ import annotations

from pydantic import BaseModel, Field


class AdminFeatures(BaseModel):
    local_mcp_servers: bool = Field(
        description=(
            "Whether a new local MCP server (one that runs on an employee's machine through "
            "the desktop app) can be added. False while the desktop app is parked; existing "
            "local servers stay editable either way."
        )
    )
