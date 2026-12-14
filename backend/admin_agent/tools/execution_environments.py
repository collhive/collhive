"""Read-only Admin Control tools over execution environments.

Thin adapters over ``backend.services.execution_environments`` — never
reimplementing admin logic — and ``mutating=False``, so the confirm gate in
``wrapper.run_admin_tool`` does not apply to them.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.execution_environments import ExecutionEnvironmentResponse
from backend.services.actor import Actor
from backend.services.execution_environments import (
    get_execution_environment as _get_service,
)
from backend.services.execution_environments import (
    list_execution_environments as _list_service,
)


class ListExecutionEnvironmentsInput(BaseModel):
    """No parameters — lists every execution environment."""


class GetExecutionEnvironmentInput(BaseModel):
    environment_id: UUID


@admin_tool(
    name="list_environments",
    mutating=False,
    input_model=ListExecutionEnvironmentsInput,
    description=(
        "(Tools page, Environments tab.) "
        "List every execution environment: an on-demand sandbox (a small Debian "
        "image with admin-chosen apt packages) a persona can attach like an MCP "
        "server. Each has its id (the MCP server id personas attach), base image, "
        "packages, whether Python / Node.js is on with its pip / npm packages and the "
        "install-scripts switch, internet access, whether the shell 'exec' tool is on, idle "
        "timeout, maximum lifetime, instance ceiling, its declared tools (argv "
        "templates: tokens and 'only when' groups) and the full tool list its "
        "manifest exposes (built-ins "
        "session_start, session_end, read_file, write_file, import_attachment, exec when "
        "on, plus the "
        "declared tools), its image hash and image_status (none, building, ready, "
        "failed or stale) with the latest build (its error names a pip / npm package that "
        "failed to install) and the package versions the last build installed "
        "(installed), and its test_status (untested, passed, "
        "failed or stale) with the latest test run. running_sessions is how many "
        "sandboxes of it are running now (live sessions; list_environment_sessions "
        "shows them). A sandbox starts on a persona's first call to one of its tools in "
        "chat or an automation run, and ends when it is idle too long or reaches its "
        "maximum lifetime. Read-only."
    ),
)
async def list_environments(
    args: ListExecutionEnvironmentsInput, *, actor: Actor
) -> list[ExecutionEnvironmentResponse]:
    return await _list_service()


@admin_tool(
    name="get_environment",
    mutating=False,
    input_model=GetExecutionEnvironmentInput,
    description=(
        "(Tools page, Environments tab.) Get one execution environment by its id. Read-only."
    ),
)
async def get_environment(
    args: GetExecutionEnvironmentInput, *, actor: Actor
) -> ExecutionEnvironmentResponse:
    return await _get_service(args.environment_id)
