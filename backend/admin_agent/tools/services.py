"""Read-only Admin Control tools over services.

Thin adapters over ``backend.services.tool_services`` and
``backend.services.service_secrets`` - never reimplementing admin logic - and
``mutating=False``, so the confirm gate does not apply to them. A service is a
tool function an admin writes (Python or Node.js) that CollHive runs as each
employee; the Admin Assistant may read all of it, source included, to explain or
change it. Secret VALUES are not readable by anyone: ``list_service_secrets``
returns names, whether each is set and when.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.tool_services import (
    ServiceBuildResponse,
    ServiceBuildSummary,
    ServiceContainerSummary,
    ServiceResponse,
    ServiceRevisionResponse,
    ServiceRevisionSummary,
    ServiceSecretsResponse,
    ServiceSecretStatus,
    ServiceSessionSummary,
    ServiceStatusResponse,
)
from backend.services import service_secrets
from backend.services.actor import Actor
from backend.services.tool_services import get_build as _get_build_service
from backend.services.tool_services import get_revision as _get_revision_service
from backend.services.tool_services import get_service as _get_service
from backend.services.tool_services import get_service_daemons as _get_daemons_service
from backend.services.tool_services import get_service_status as _get_status_service
from backend.services.tool_services import list_builds as _list_builds_service
from backend.services.tool_services import list_live_containers as _list_containers_service
from backend.services.tool_services import list_revisions as _list_revisions_service
from backend.services.tool_services import list_service_sessions as _list_sessions_service
from backend.services.tool_services import list_services as _list_service


class ListServicesInput(BaseModel):
    """No parameters - lists every service."""


class GetServiceInput(BaseModel):
    service_id: UUID


class ListServiceVersionsInput(BaseModel):
    service_id: UUID


class GetServiceVersionInput(BaseModel):
    service_id: UUID
    revision_id: UUID


class GetServiceStatusInput(BaseModel):
    service_id: UUID


class ListServiceSecretsInput(BaseModel):
    service_id: UUID


def _without_source(service: ServiceResponse) -> dict[str, object]:
    """A service as the list reports it: everything but the (up to 256 KiB)
    source and the draft's full tool schemas - ``get_service`` has those."""
    data = service.model_dump(mode="json", exclude={"source", "tools"})
    data["source_bytes"] = len(service.source.encode())
    data["source_lines"] = len(service.source.splitlines())
    data["draft_tool_names"] = [t.name for t in service.tools]
    return data


@admin_tool(
    name="list_services",
    mutating=False,
    input_model=ListServicesInput,
    description=(
        "(Tools page, Services tab.) "
        "List every service: a tool function an admin writes (Python or Node.js) that "
        "CollHive runs in a sandbox AS THE EMPLOYEE, with their own credential or account. "
        "Each has its id (the MCP server id personas attach), runtime, whether it is "
        "enabled, the PUBLISHED version employees call (published_revision) and the "
        "DRAFT being edited (draft_revision, its tool names in draft_tool_names), "
        "has_unpublished_changes, manifest_tool_names (the tools a persona can attach: "
        "those of the published version), the network allowlist, auth type, timeouts, "
        "image_status (none, building, ready, failed or stale), missing_secrets (secret "
        "names its code reads that have no value) and the size of its source (not the "
        "source itself: get_service has it). A service nobody published is not callable "
        "by employees. Read-only."
    ),
)
async def list_services(args: ListServicesInput, *, actor: Actor) -> list[dict[str, object]]:
    return [_without_source(s) for s in await _list_service()]


@admin_tool(
    name="get_service",
    mutating=False,
    input_model=GetServiceInput,
    description=(
        "(Tools page, Services tab.) "
        "Get one service by id, with its full source code (the draft: what the editor "
        "shows), the draft's tools with their input schemas, the published version, "
        "packages, network allowlist, auth settings (a client secret is never returned: "
        "has_oauth_client_secret), limits, the data folder (storage_enabled, storage_size_mb, "
        "and what the runner last reported: storage_used_bytes, storage_locked when it is full "
        "and read-only for calls, storage_measured_at; forget_user_hook: whether the published "
        "version removes a deleted employee's data from the folder itself, and "
        "pending_forget_jobs / forget_user_last_error: removals that keep failing, and "
        "forget_jobs_without_hook: removals waiting for a version with the hook), "
        "image status and the latest build. "
        "Read-only."
    ),
)
async def get_service(args: GetServiceInput, *, actor: Actor) -> ServiceResponse:
    service = await _get_service(args.service_id)
    # A secret someone pasted into the code is replaced by its name before the model
    # reads it; the admin's own page still shows the real source (they edit it).
    values = await service_secrets.load_values(args.service_id)
    return service.model_copy(
        update={"source": service_secrets.redact_secrets(service.source, values)}
    )


@admin_tool(
    name="list_service_versions",
    mutating=False,
    input_model=ListServiceVersionsInput,
    description=(
        "(Tools page, Services tab.) "
        "List a service's versions, newest first: each save of the code or the packages "
        "writes a new unpublished version (number 1, 2, 3...), with its status (queued, "
        "running, succeeded or failed), the error of a failed extraction (it names the "
        "line it refers to), its code hash and times. Employees call only the published "
        "version; publishing another (or an older one, a rollback) is "
        "publish_service_version / rollback_service_version. get_service_version has a "
        "version's source, tools and the diff against the version before it. Read-only."
    ),
)
async def list_service_versions(
    args: ListServiceVersionsInput, *, actor: Actor
) -> list[ServiceRevisionSummary]:
    return await _list_revisions_service(args.service_id)


@admin_tool(
    name="get_service_version",
    mutating=False,
    input_model=GetServiceVersionInput,
    description=(
        "(Tools page, Services tab.) "
        "Get one version of a service by its revision id (from list_service_versions): "
        "its frozen source code, the tools extracted from it, whether it is the published "
        "one, and a unified diff of its code against the newest earlier version with "
        "different code (diff_from_previous; diff_truncated when it was cut). Read-only."
    ),
)
async def get_service_version(
    args: GetServiceVersionInput, *, actor: Actor
) -> ServiceRevisionResponse:
    version = await _get_revision_service(args.service_id, args.revision_id)
    values = await service_secrets.load_values(args.service_id)
    return version.model_copy(
        update={
            "source": service_secrets.redact_secrets(version.source, values),
            "diff_from_previous": (
                service_secrets.redact_secrets(version.diff_from_previous, values)
                if version.diff_from_previous is not None
                else None
            ),
        }
    )


@admin_tool(
    name="get_service_status",
    mutating=False,
    input_model=GetServiceStatusInput,
    description=(
        "(Tools page, Services tab.) "
        "Say where a service stands and why it may not work yet: its image status and the "
        "latest image build (its error and log tail name a package that failed to "
        "install), the newest version's extraction error with the source line it names "
        "(extraction_error, extraction_error_line), whether a version is published and "
        "whether there are unpublished changes, the secret names its code reads that "
        "have no value (missing_secrets), and its live warm containers. Read-only."
    ),
)
async def get_service_status(args: GetServiceStatusInput, *, actor: Actor) -> ServiceStatusResponse:
    return await _get_status_service(args.service_id)


@admin_tool(
    name="list_service_secrets",
    mutating=False,
    input_model=ListServiceSecretsInput,
    description=(
        "(Tools page, Services tab.) "
        "List a service's secrets: NAMES only, whether each is set and when - a value "
        "cannot be read back by anyone. Also lists the names the draft code reads as "
        'context.secrets["NAME"] (referenced) and which of those have no value yet '
        "(missing): ask the admin for each value and set it with set_service_secret. "
        "Read-only."
    ),
)
async def list_service_secrets(
    args: ListServiceSecretsInput, *, actor: Actor
) -> ServiceSecretsResponse:
    overview = await service_secrets.list_secrets(args.service_id)
    return ServiceSecretsResponse(
        secrets=[
            ServiceSecretStatus(name=s.name, updated_at=s.updated_at) for s in overview.secrets
        ],
        referenced=overview.referenced,
        missing=overview.missing,
    )


class ListServiceToolSettingsInput(BaseModel):
    service_id: UUID


@admin_tool(
    name="list_service_tool_settings",
    mutating=False,
    input_model=ListServiceToolSettingsInput,
    description=(
        "(Tools page, Services tab, Tools tab.) "
        "For a service that runs an existing MCP server (runtime stdio_mcp): its tools as the "
        "draft version lists them, each with the live settings an admin may change - whether "
        "it is enabled, its classification (server = as the server annotates it, read_only, "
        "write, destructive; this decides whether employees are asked before it runs), what "
        "the server itself says, and the description the model reads (and the admin's override "
        "of it). A python or node service lists its tools with streams (whether the tool shows a "
        "live view now) and live_view_override (the admin's switch, null = the definition's). "
        "Read-only."
    ),
)
async def list_service_tool_settings(
    args: ListServiceToolSettingsInput, *, actor: Actor
) -> dict[str, Any]:
    service = await _get_service(args.service_id)
    tools = []
    for t in service.tools:
        overridden = t.read_only_override is not None or t.destructive_override is not None
        classification = (
            ("destructive" if t.destructive else "read_only" if t.read_only else "write")
            if overridden
            else "server"
        )
        tools.append(
            {
                "name": t.name,
                "enabled": t.enabled,
                "classification": classification,
                "effective": "destructive"
                if t.destructive
                else "read_only"
                if t.read_only
                else "write",
                "server_says": "destructive"
                if t.server_destructive
                else "read_only"
                if t.server_read_only
                else "write",
                "description": t.description,
                "description_override": t.description_override,
                "server_description": t.server_description,
                # A python or node service's live view: whether the tool streams now, and the
                # admin's switch (null = follows the definition).
                "streams": t.streams,
                "live_view_override": t.live_view_override,
            }
        )
    return {"service_id": str(args.service_id), "runtime": service.runtime, "tools": tools}


class ListServiceContainersInput(BaseModel):
    service_id: UUID | None = None


class ListServiceSessionsInput(BaseModel):
    service_id: UUID


class ListServiceBuildsInput(BaseModel):
    service_id: UUID


class GetServiceBuildInput(BaseModel):
    service_id: UUID
    build_id: UUID


@admin_tool(
    name="list_service_containers",
    mutating=False,
    input_model=ListServiceContainersInput,
    description=(
        "(Tools page, Services tab, Status.) "
        "List the live warm containers of services (starting or running), newest first - one "
        "service's with service_id. Each has its container id (stop_service_container takes it), "
        "the service, the version it runs (and whether that is the published one), when it "
        "started and was last used, and when its idle and lifetime leases would end it. A "
        "container serves every employee's calls of one version and names no employee. "
        "Read-only."
    ),
)
async def list_service_containers(
    args: ListServiceContainersInput, *, actor: Actor
) -> list[ServiceContainerSummary]:
    return await _list_containers_service(args.service_id)


@admin_tool(
    name="list_service_sessions",
    mutating=False,
    input_model=ListServiceSessionsInput,
    description=(
        "(Tools page, Services tab, Status.) "
        "List the kept-open processes of a service whose lifecycle is per_user (a service that "
        "runs an existing MCP server keeps one process per employee and credential): the "
        "employee (id, email, name), the version it runs, when it started and was last used, "
        "whether a request is running in it and how many it served. Never a credential. Each "
        "has an opaque id (end_service_session takes it). A per_call service has none. "
        "Read-only."
    ),
)
async def list_service_sessions(
    args: ListServiceSessionsInput, *, actor: Actor
) -> list[ServiceSessionSummary]:
    return await _list_sessions_service(args.service_id)


class GetServiceDaemonsInput(BaseModel):
    service_id: UUID


@admin_tool(
    name="get_service_daemons",
    mutating=False,
    input_model=GetServiceDaemonsInput,
    description=(
        "(Tools page, Services tab, Status.) "
        "A service's daemons (long-running processes its container keeps up, such as a search "
        "engine): for the PUBLISHED version, each daemon's definition, its live state "
        "(starting, ready, restarting, exhausted, stopped; not_running when no container is "
        "live; unknown when the runner could not be asked - live_error says why), restart "
        "count, last exit code and the end of its output (secrets scrubbed), and whether "
        "CollHive gave up on it (failed, failed_until). draft_daemons lists the draft's when "
        "they differ: they run once that version is published. restart_service_daemons clears "
        "a failed daemon. Read-only."
    ),
)
async def get_service_daemons(args: GetServiceDaemonsInput, *, actor: Actor):
    return await _get_daemons_service(args.service_id)


@admin_tool(
    name="list_service_builds",
    mutating=False,
    input_model=ListServiceBuildsInput,
    description=(
        "(Tools page, Services tab, Status.) "
        "List a service's image builds, newest first: each with its status (queued, running, "
        "succeeded or failed), the image hash and times, without the log. get_service_build "
        "reads one build's error and log tail (where a failed install names the package). "
        "Read-only."
    ),
)
async def list_service_builds(
    args: ListServiceBuildsInput, *, actor: Actor
) -> list[ServiceBuildSummary]:
    return await _list_builds_service(args.service_id)


@admin_tool(
    name="get_service_build",
    mutating=False,
    input_model=GetServiceBuildInput,
    description=(
        "(Tools page, Services tab, Status.) "
        "Get one image build of a service by its build id (from list_service_builds): its "
        "status, error, the tail of its log and its times. Read-only."
    ),
)
async def get_service_build(args: GetServiceBuildInput, *, actor: Actor) -> ServiceBuildResponse:
    return await _get_build_service(args.service_id, args.build_id)
