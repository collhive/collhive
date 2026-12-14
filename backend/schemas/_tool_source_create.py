"""Shared create-schema guard for tool sources (decision 2026-10-20).

A tool source has no stored slug: ``display_name`` is its only name. The four
create schemas (MCP server, local server, API wrapper, execution environment)
used to take a ``name``; sending one now is a 422 rather than a silently
ignored field, so no client keeps believing it names the server. Only ``name``
is refused: other unknown fields keep their earlier behaviour (the MCP server
create, for one, has always dropped a ``static_api_key`` sent on create).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, model_validator

NAME_REFUSED = (
    "A tool source has no 'name': display_name is its only name (unique across "
    "every tool source) — remove 'name' from the request."
)


class RefusesNameField(BaseModel):
    """Base of the four tool-source create schemas: a ``name`` key is a 422."""

    @model_validator(mode="before")
    @classmethod
    def _refuse_name(cls, data: Any) -> Any:
        if isinstance(data, dict) and "name" in data:
            raise ValueError(NAME_REFUSED)
        return data
