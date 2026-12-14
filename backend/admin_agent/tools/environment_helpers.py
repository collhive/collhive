"""Admin Control tools over the helper library.

Thin adapters over ``backend.services.environment_helpers``, the same
functions the REST routes call. ``list_environment_helpers`` and
``get_environment_helper`` are read-only (admins see every user's helpers and
their code); ``delete_environment_helper`` is ``mutating=True``, so nothing is
deleted until the admin approves it in the panel (``wrapper.run_admin_tool``'s
confirm gate); a missing id becomes a clean ``error`` result there.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.schemas.execution_environments import (
    EnvironmentHelperDetail,
    EnvironmentHelperSummary,
)
from backend.services.actor import Actor
from backend.services.environment_helpers import admin_delete_helper as _delete_service
from backend.services.environment_helpers import get_helper_for_admin as _get_service
from backend.services.environment_helpers import list_for_environment as _list_service


class ListEnvironmentHelpersInput(BaseModel):
    environment_id: UUID


class EnvironmentHelperInput(BaseModel):
    environment_id: UUID
    helper_id: UUID


@admin_tool(
    name="list_environment_helpers",
    mutating=False,
    input_model=ListEnvironmentHelpersInput,
    description=(
        "(Tools page, Environments tab.) "
        "List the helper scripts the model has saved in one environment, for every user: "
        "id, owner (id, email, name), persona, file name, one-line description, size in "
        "bytes, last change and when it was last used. Helpers are private to a user, a "
        "persona and an environment; admins may see and delete them. No code (use "
        "get_environment_helper). Read-only."
    ),
)
async def list_environment_helpers(
    args: ListEnvironmentHelpersInput, *, actor: Actor
) -> list[EnvironmentHelperSummary]:
    return await _list_service(args.environment_id)


@admin_tool(
    name="get_environment_helper",
    mutating=False,
    input_model=EnvironmentHelperInput,
    description=(
        "(Tools page, Environments tab.) "
        "Show one saved helper script with its code, by its id (from "
        "list_environment_helpers) and its environment's id. Read-only."
    ),
)
async def get_environment_helper(
    args: EnvironmentHelperInput, *, actor: Actor
) -> EnvironmentHelperDetail:
    return await _get_service(args.environment_id, args.helper_id)


@admin_tool(
    name="delete_environment_helper",
    mutating=True,
    input_model=EnvironmentHelperInput,
    # The environment's edit page lists its helpers.
    on_success_ui=UiEffect(
        navigate=Ref(
            "result.environment_id",
            template=ADMIN_PAGE_ROUTES[AdminPage.ENVIRONMENTS] + "/{}",
        )
    ),
    description=(
        "(Tools page, Environments tab.) "
        "Delete one user's saved helper script by its id (from list_environment_helpers) "
        "and its environment's id. The user's running session keeps its copy until its "
        "next call; later sessions no longer have it. MUTATING — this call is blocked "
        "until the admin explicitly confirms it in the panel; if declined, nothing is "
        "deleted."
    ),
)
async def delete_environment_helper(
    args: EnvironmentHelperInput, *, actor: Actor
) -> dict[str, object]:
    await _delete_service(actor, args.environment_id, args.helper_id)
    return {
        "deleted": True,
        "helper_id": str(args.helper_id),
        "environment_id": str(args.environment_id),
    }
