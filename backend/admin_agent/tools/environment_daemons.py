"""Admin Control tools over a workspace's daemons (background processes).

Thin adapters over the same service functions the REST routes call.
``get_environment_daemons`` is read-only. ``update_environment_daemons`` (the declared daemons of
an environment) and ``restart_environment_session_daemons`` (the daemons of one running sandbox)
are ``mutating=True``: nothing changes until the admin approves it in the panel.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.schemas.execution_environments import (
    EnvironmentSessionDaemonsRestarted,
    ExecutionEnvironmentPatch,
    ExecutionEnvironmentResponse,
)
from backend.schemas.workspace_daemons import WorkspaceDaemonDefinition, WorkspaceDaemonsBody
from backend.services.actor import Actor
from backend.services.confirm_details import ConfirmDetails
from backend.services.environment_session_admin import get_session_daemons as _session_daemons
from backend.services.environment_session_admin import (
    restart_session_daemons as _restart_session_daemons,
)
from backend.services.execution_environments import get_execution_environment
from backend.services.execution_environments import (
    update_execution_environment as _update_service,
)

_LIST_ROUTE = ADMIN_PAGE_ROUTES[AdminPage.ENVIRONMENTS]

_DAEMON_RULES = (
    "A workspace may declare at most 4 daemons: long-running processes (a headless browser, a "
    "local database) started with every session's sandbox, kept up between tool calls and "
    "stopped with the session; its tools reach them on localhost. Each session has its OWN "
    "daemons, so one may hold that employee's state (sign-ins, open pages). Each has a "
    "lower-case name (unique, a letter then letters, digits or hyphens, up to 32), a command "
    "(an argv list, no shell), an optional ready check ({port} or {command}, with a "
    "timeout_seconds, default 60: calls wait for it), restart 'on_failure' (the default: "
    "restarted after it exits, with a growing wait, until it fails 5 times in a row and is "
    "given up on) or 'never', its memory_mib and max_processes (counted INSIDE the sandbox's "
    "own memory and processes: at least 256 MiB and 64 processes must be left for the commands, "
    "or the save is refused naming the field) and an env. When the employee stops a running "
    "command the daemons restart (their state is lost; the next result says so); a command "
    "that times out leaves them running. A change is a new image."
)


class GetEnvironmentDaemonsInput(BaseModel):
    environment_id: UUID


class UpdateEnvironmentDaemonsInput(BaseModel):
    environment_id: UUID
    daemons: WorkspaceDaemonsBody


class RestartEnvironmentSessionDaemonsInput(BaseModel):
    session_id: UUID


def _text(daemons: list[WorkspaceDaemonDefinition]) -> str:
    if not daemons:
        return "none"
    return "; ".join(
        f"{d.name}: {' '.join(d.command)} (restart {d.restart}, {d.memory_mib} MiB, "
        f"{d.max_processes} processes"
        + (
            ""
            if d.ready is None
            else f", ready on "
            f"{f'port {d.ready.port}' if d.ready.port is not None else ' '.join(d.ready.command)}"
        )
        + ")"
        for d in daemons
    )


@admin_tool(
    name="get_environment_daemons",
    mutating=False,
    input_model=GetEnvironmentDaemonsInput,
    description=(
        "(Tools page, Environments tab, the environment's Daemons card.) "
        "Show an execution environment's declared daemons (background processes started with "
        "each session's sandbox): name, command, ready check, restart policy, memory and "
        f"process limits, env. {_DAEMON_RULES} Read-only."
    ),
)
async def get_environment_daemons(
    args: GetEnvironmentDaemonsInput, *, actor: Actor
) -> dict[str, Any]:
    environment = await get_execution_environment(args.environment_id)
    return {
        "environment_id": str(environment.id),
        "daemons": [d.model_dump(mode="json") for d in environment.daemons],
    }


async def _update_confirm_details(
    args: UpdateEnvironmentDaemonsInput, *, actor: Actor
) -> ConfirmDetails:
    current = await get_execution_environment(args.environment_id)
    after = [WorkspaceDaemonDefinition(**d.model_dump()) for d in args.daemons]
    return ConfirmDetails(
        columns=["Setting", "Now", "After"],
        rows=[["Daemons", _text(current.daemons), _text(after)]],
        notes=[
            f"Environment: {current.display_name}",
            "A change queues an image build; sandboxes already running keep the daemons they "
            "started with.",
        ],
    )


@admin_tool(
    name="update_environment_daemons",
    mutating=True,
    input_model=UpdateEnvironmentDaemonsInput,
    confirm_details=_update_confirm_details,
    on_success_ui=UiEffect(navigate=Ref("result.id", template=_LIST_ROUTE + "/{}")),
    description=(
        "(Tools page, Environments tab, the environment's Daemons card.) "
        "Replace an execution environment's declared daemons with the list you send (an empty "
        f"list removes them all). {_DAEMON_RULES} "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if declined, "
        "nothing changes."
    ),
)
async def update_environment_daemons(
    args: UpdateEnvironmentDaemonsInput, *, actor: Actor
) -> ExecutionEnvironmentResponse:
    return await _update_service(
        actor, args.environment_id, ExecutionEnvironmentPatch(daemons=args.daemons)
    )


async def _restart_confirm_details(
    args: RestartEnvironmentSessionDaemonsInput, *, actor: Actor
) -> ConfirmDetails:
    current = await _session_daemons(args.session_id)
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[["Background processes", ", ".join(d.name for d in current.daemons) or "(none)"]],
        notes=[
            "Restarts the sandbox's background processes only: the sandbox and its /work stay. "
            "What they held in memory (sign-ins, open pages) is lost, and the next call says so."
        ],
    )


@admin_tool(
    name="restart_environment_session_daemons",
    mutating=True,
    input_model=RestartEnvironmentSessionDaemonsInput,
    confirm_details=_restart_confirm_details,
    on_success_ui=UiEffect(
        navigate=Ref("result.id", template=_LIST_ROUTE + "/sandboxes/{}"),
    ),
    description=(
        "(Tools page, Environments tab, a sandbox's page.) "
        "Restart the background processes (daemons) of a running sandbox by its session id "
        "(from list_environment_sessions): use it when one is stuck or exhausted. The sandbox, "
        "its /work and the commands running stay; the daemons stop and start again, so their "
        "state (sign-ins, open pages) is lost. Audited. MUTATING - blocked until the admin "
        "explicitly confirms it in the panel; if declined, nothing is restarted."
    ),
)
async def restart_environment_session_daemons(
    args: RestartEnvironmentSessionDaemonsInput, *, actor: Actor
) -> EnvironmentSessionDaemonsRestarted:
    return await _restart_session_daemons(actor, args.session_id)
