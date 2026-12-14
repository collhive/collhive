"""Admin Control tool: which CollHive version is running. A thin
adapter over ``backend.services.release_info`` - the function the REST route
calls. Read-only."""

from __future__ import annotations

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.release_info import VersionInfo
from backend.services.actor import Actor
from backend.services.release_info import get_version_info


class GetCollHiveVersionInput(BaseModel):
    pass


@admin_tool(
    name="get_collhive_version",
    mutating=False,
    input_model=GetCollHiveVersionInput,
    description=(
        "(Overview, running version.) "
        "Show which CollHive build is running: the release (X.Y.Z; empty for an unreleased "
        "build), the git commit it was built from, when it was built, and the environment "
        "(development, staging, production). Any of the first three can be unknown. Read-only."
    ),
)
async def get_collhive_version(args: GetCollHiveVersionInput, *, actor: Actor) -> VersionInfo:
    return get_version_info()
