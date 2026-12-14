"""Read-only Admin Control tool over user <-> persona connections —
parity for ``GET /api/admin/users/{id}/personas``.

A thin adapter over ``backend.services.user_personas.list_user_personas``;
``mutating=False``.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.personas import UserPersonaConnection
from backend.services.actor import Actor
from backend.services.user_personas import list_user_personas as _list_user_personas


class ListUserPersonasInput(BaseModel):
    user_id: UUID


@admin_tool(
    name="list_user_personas",
    mutating=False,
    input_model=ListUserPersonasInput,
    description=(
        "List the personas a user (by user_id) is connected to: persona id, "
        "name, description, whether the persona is enabled, and when the "
        "connection was made. A connected persona shows in that employee's "
        "persona picker. Read-only."
    ),
)
async def list_user_personas(
    args: ListUserPersonasInput, *, actor: Actor
) -> list[UserPersonaConnection]:
    return await _list_user_personas(args.user_id)
