"""Mutating Admin Control tools over user <-> persona connections
— parity for ``POST``/``DELETE
/api/admin/users/{id}/personas/{persona_id}``.

Thin adapters over ``backend.services.user_personas``; both are
``mutating=True``, so every call goes through ``wrapper.run_admin_tool``'s
confirm gate — blocked until the admin explicitly approves it. Service
errors (404/409) are mapped to a clean error result by the wrapper.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.personas import UserPersonaConnection
from backend.services.actor import Actor
from backend.services.user_personas import connect_user_persona as _connect
from backend.services.user_personas import disconnect_user_persona as _disconnect


class UserPersonaInput(BaseModel):
    user_id: UUID
    persona_id: UUID


@admin_tool(
    name="connect_user_persona",
    mutating=True,
    input_model=UserPersonaInput,
    description=(
        "Connect a user (by user_id) to a persona (by persona_id): the "
        "persona shows in that employee's persona picker and the user can "
        "use every skill and automation it offers — a connection is what "
        "grants access. Connecting a pair that is already connected is a "
        "harmless no-op. MUTATING — this call is blocked "
        "until the admin explicitly confirms it in the panel; if declined, "
        "nothing is connected."
    ),
)
async def connect_user_persona(args: UserPersonaInput, *, actor: Actor) -> UserPersonaConnection:
    return await _connect(actor, args.user_id, args.persona_id)


@admin_tool(
    name="disconnect_user_persona",
    mutating=True,
    input_model=UserPersonaInput,
    description=(
        "Disconnect a user (by user_id) from a persona (by persona_id): the "
        "user loses the persona's skills and automations unless another of "
        "their personas offers them. Returns an error result if the two are "
        "not connected. MUTATING — "
        "this call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is disconnected."
    ),
)
async def disconnect_user_persona(args: UserPersonaInput, *, actor: Actor) -> dict[str, object]:
    await _disconnect(actor, args.user_id, args.persona_id)
    return {
        "disconnected": True,
        "user_id": str(args.user_id),
        "persona_id": str(args.persona_id),
    }
