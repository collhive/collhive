"""Read-only Admin Control tools over sandbox runners.

A sandbox runner is a machine that runs environments and services in containers. These tools
read the registry and a runner's health; the writes are in ``sandbox_runners_write``. The access
token is write-only: only ``has_token`` is ever returned.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.sandbox_runners import SandboxRunnersResponse
from backend.services import sandbox_runners as runners
from backend.services.actor import Actor


class ListSandboxRunnersInput(BaseModel):
    """No parameters - lists every sandbox runner."""


class SandboxRunnerIdInput(BaseModel):
    runner_id: UUID


@admin_tool(
    name="list_sandbox_runners",
    mutating=False,
    input_model=ListSandboxRunnersInput,
    description=(
        "(System page, Sandbox runners.) "
        "List the sandbox runners (the machines that run environments and services in "
        "containers): each has its id, display name, address (base_url), whether it is "
        "enabled and the default (new environments and services, and any with no runner of "
        "their own, use the default), has_token (whether an access token is stored - a token "
        "can never be read back), tls_ca (a private certificate authority, public), its last "
        "health check (checked_at, check_ok, check_error and the id the runner reported), its "
        "sandbox size (default_cpus / default_memory_mib / default_work_mib: what a record that "
        "asks for nothing gets; max_cpus / max_memory_mib / max_work_mib: the most one may ask "
        "for; memory and work space in MiB), the Docker host's capacity from its last check "
        "(host_cpus, host_memory_mib; a maximum above them is not enforced but Docker refuses a "
        "sandbox with more CPUs than the host has), dedicated (whether the runner is kept for "
        "GPU sandboxes: a GPU runs only on a dedicated runner), gpus (the GPUs its last check "
        "reported: id, vendor, model, memory_mib and in_use_by, the environment holding it; "
        "empty for a runner with none) and "
        "in_use (how many environments, services and running sandboxes it serves). Also "
        "implicit_default: the in-process development runner, shown only while there is no "
        "runner at all. Read-only."
    ),
)
async def list_sandbox_runners(
    args: ListSandboxRunnersInput, *, actor: Actor
) -> SandboxRunnersResponse:
    return await runners.list_runners()


@admin_tool(
    name="check_sandbox_runner",
    mutating=False,
    input_model=SandboxRunnerIdInput,
    description=(
        "(System page, Sandbox runners.) "
        "Check a sandbox runner NOW by id: call its health route and record the result on the "
        "runner (the same as 'Check now' in the panel; a periodic check also runs every minute). "
        "The answer is the runner with check_ok, check_error and checked_at - a failed check is "
        "recorded and returned, not raised. It changes no setting, so it needs no "
        "confirmation."
    ),
)
async def check_sandbox_runner(args: SandboxRunnerIdInput, *, actor: Actor) -> dict[str, Any]:
    return (await runners.check_runner(args.runner_id)).model_dump(mode="json")
