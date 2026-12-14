"""Admin Control tool over platform activity: a thin
adapter over ``backend.services.platform_activity`` - the same function the
REST route calls. Read-only."""

from __future__ import annotations

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.platform_activity import PlatformActivity
from backend.services.actor import Actor
from backend.services.platform_activity import platform_activity as _activity_service


class GetPlatformActivityInput(BaseModel):
    pass


@admin_tool(
    name="get_platform_activity",
    mutating=False,
    input_model=GetPlatformActivityInput,
    description=(
        "Show what the platform is doing right now: database connections (total, by state, "
        "who holds them), each running process with its pool and calls in flight, the chat "
        "turns queued, running or paused (user, persona, current step, connections held), "
        "and what automation runs, requests and background work hold. Live only; it "
        "contains no content - no prompts, answers or conversation titles. Read-only."
    ),
)
async def get_platform_activity(
    args: GetPlatformActivityInput, *, actor: Actor
) -> PlatformActivity:
    return await _activity_service()
