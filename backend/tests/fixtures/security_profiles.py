"""Test helper for security profiles.

``assign_profile`` builds a profile with the given list entries on the
caller's own session (``flush`` only — it lands in the test's rolled-back
transaction) and assigns it to a user.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models.identity import User
from backend.db.models.security_profiles import (
    SecurityProfile,
    SecurityProfileServer,
    SecurityProfileTool,
)


async def make_profile(
    db: AsyncSession,
    *,
    name: str | None = None,
    servers: Mapping[UUID, str] | None = None,
    tools: Mapping[tuple[UUID, str], str] | None = None,
    restrict_servers: bool | None = None,
) -> SecurityProfile:
    """A profile with *servers* (``{server_id: effect}``) and *tools*
    (``{(server_id, tool): effect}``) — a profile has no skill list
    (migration 0109)."""
    # Whitelist mode is explicit; like the API, a server
    # allow entry turns the flag on unless the caller says otherwise.
    profile = SecurityProfile(
        name=name or f"profile-{uuid.uuid4()}",
        restrict_servers=(
            restrict_servers
            if restrict_servers is not None
            else any(e == "allow" for e in (servers or {}).values())
        ),
    )
    db.add(profile)
    await db.flush()
    for server_id, effect in (servers or {}).items():
        db.add(SecurityProfileServer(profile_id=profile.id, mcp_server_id=server_id, effect=effect))
    for (server_id, tool), effect in (tools or {}).items():
        db.add(
            SecurityProfileTool(
                profile_id=profile.id, mcp_server_id=server_id, mcp_tool=tool, effect=effect
            )
        )
    await db.flush()
    return profile


async def assign(db: AsyncSession, user_id: UUID, profile_id: UUID | None) -> None:
    await db.execute(update(User).where(User.id == user_id).values(security_profile_id=profile_id))
    await db.flush()


async def assign_profile(db: AsyncSession, user_id: UUID, **entries) -> SecurityProfile:
    """``make_profile(**entries)`` assigned to *user_id*."""
    profile = await make_profile(db, **entries)
    await assign(db, user_id, profile.id)
    return profile
