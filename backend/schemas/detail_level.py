"""The answer detail level on the wire: ``plain | balanced | technical`` (``None`` = not set).

``DetailLevelLiteral`` is the Literal twin of ``backend.db.constants.DetailLevel`` so OpenAPI and
TypeScript get a closed enum (``test_detail_level_literal.py`` pins the two together). The same
request body sets or clears the level on a user and on a group."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

DetailLevelLiteral = Literal["plain", "balanced", "technical"]


class DetailLevelRequest(BaseModel):
    """Body of ``PATCH /api/admin/users/{id}/detail-level`` and
    ``PATCH /api/admin/groups/{id}/detail-level``: the level to set, or ``null`` to clear it
    (the field itself is required)."""

    detail_level: DetailLevelLiteral | None
