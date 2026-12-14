"""Admin Control tools over running sandboxes.

Thin adapters over ``backend.services.environment_session_admin`` — the same
functions the REST routes call. ``list_environment_sessions`` is read-only;
``get_environment_session`` is read-only too: one sandbox's View page
(live or ended). ``stop_environment_session`` is ``mutating=True``, so nothing is stopped
until the admin approves it in the panel (``wrapper.run_admin_tool``'s
confirm gate); a missing id becomes a clean ``error`` result there.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.schemas.execution_environments import (
    EnvironmentSessionDetail,
    EnvironmentSessionStopResponse,
    EnvironmentSessionSummary,
)
from backend.services.actor import Actor
from backend.services.environment_session_admin import get_session_detail as _detail_service
from backend.services.environment_session_admin import list_live_sessions as _list_service
from backend.services.environment_session_admin import stop_session as _stop_service


class ListEnvironmentSessionsInput(BaseModel):
    environment_id: UUID | None = None


class StopEnvironmentSessionInput(BaseModel):
    session_id: UUID


class GetEnvironmentSessionInput(BaseModel):
    session_id: UUID


@admin_tool(
    name="list_environment_sessions",
    mutating=False,
    input_model=ListEnvironmentSessionsInput,
    description=(
        "(Tools page, Environments tab.) "
        "List the running sandboxes: the live sessions of execution environments (status "
        "'starting' or 'running'), optionally only one environment's (environment_id). "
        "Each has its session id, environment (id and name), user (id, email, name), what "
        "uses it (owner_kind 'conversation' or 'automation_run', and its id — never any "
        "conversation content), status, started_at, last_used_at, the environment's idle "
        "timeout and maximum lifetime, and idle_expires_at / lifetime_expires_at (the "
        "earlier of the two is when it ends on its own). Read-only."
    ),
)
async def list_environment_sessions(
    args: ListEnvironmentSessionsInput, *, actor: Actor
) -> list[EnvironmentSessionSummary]:
    return await _list_service(args.environment_id)


@admin_tool(
    name="get_environment_session",
    mutating=False,
    input_model=GetEnvironmentSessionInput,
    description=(
        "(Tools page, Environments tab.) "
        "Show one sandbox, running or ended, by its session id (from "
        "list_environment_sessions): its environment and whether it started on an older "
        "version of it, the user, what uses it (a conversation or an automation run — never "
        "any content), status, times, why it ended; the tool calls made in it (time, tool, "
        "duration, ok or error — no arguments or results); the files copied in and out "
        "(names and sizes only); and, while it runs, its CPU, memory and workspace disk use "
        "and its processes (program names only, never command lines). Read-only."
    ),
)
async def get_environment_session(
    args: GetEnvironmentSessionInput, *, actor: Actor
) -> EnvironmentSessionDetail:
    return await _detail_service(args.session_id)


@admin_tool(
    name="stop_environment_session",
    mutating=True,
    input_model=StopEnvironmentSessionInput,
    # The sandbox's View page shows it ended.
    on_success_ui=UiEffect(
        navigate=Ref(
            "result.id",
            template=ADMIN_PAGE_ROUTES[AdminPage.ENVIRONMENTS] + "/sandboxes/{}",
        )
    ),
    description=(
        "(Tools page, Environments tab.) "
        "Stop a running sandbox by its session id (from list_environment_sessions): the "
        "session ends and its sandbox is deleted, so everything in it is erased; the "
        "user's or automation's next call to that environment starts a new, empty "
        "session. Stopping a session that already ended changes nothing (stopped: false). "
        "MUTATING — this call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is stopped."
    ),
)
async def stop_environment_session(
    args: StopEnvironmentSessionInput, *, actor: Actor
) -> EnvironmentSessionStopResponse:
    return await _stop_service(actor, args.session_id)
