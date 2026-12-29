"""Services - admin CRUD (the definition, no runtime).

The ONE owner of service logic: the REST adapter
(``backend/api/admin/tool_services.py``) calls these functions. A service is
**three tables**, the environment's shape: an ``mcp_servers`` row
(``kind='service'``, ``base_url`` NULL, ``capability_manifest`` NULL - the
manifest is synthesised from the active revision on every read,
``backend/environments/service_manifest.py``), its 1:1 ``services`` sidecar
(same id) and its ``service_revisions``. Its id everywhere is the
``mcp_servers`` id - what a persona attaches and a security profile names.

Rules decided here:

- **Validation** runs before any write, on the EFFECTIVE definition (a patch
  merged over the stored row), through
  ``backend/environments/service_validation.py``; a refusal is a
  ``ValidationError`` (422) whose ``detail`` is a ``ServiceRefusal``
  (``{code, field, message}``). The CHECK constraints are the backstop.
- **``runtime`` is fixed at create.** A patch carrying it is refused
  (``runtime_immutable``), whether or not the value differs.
- **Names**: ``display_name`` is required and is the service's only name
  (no stored slug), unique case-insensitively across every tool
  source (409), editable.
- **Auth reuses the ``mcp_servers`` columns** (the ``static_api_key`` shape,
  the OAuth settings). A service has no URL, so nothing is discovered:
  ``oauth`` needs the authorize URL, the token URL, the client ID and the client
  secret by hand (the shared OAuth planner, ``_mcp_oauth_setup``, resolves
  them with no network call), and ``static_api_key`` needs
  ``credential_scope='per_user'`` (a shared credential is a later slice).
  Switching away from OAuth, or changing its settings, deletes the stored
  employee tokens, like a native server.
- **Builds and revisions** (``backend/services/environment_builds.py``,
  ``backend/services/service_revisions.py``): a create, and a save that changes
  the image hash, queues an image build; a create, and a save that changes the
  source or the image hash, queues a revision - all in the save's own
  transaction, and the audit row carries their ids. Nothing processes a
  revision yet.
- **Delete** follows the environment's: a NON-personal skill declaring one of
  its tools blocks it (409); persona attachments, security-profile entries and
  the sidecar and revision rows go with the server (FK cascades). After the
  delete commits, the runner is asked - best effort, bounded, never failing the
  delete - to remove the service's images.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from backend.constants import (
    SERVICE_SESSION_RUNTIMES,
    service_call_memory_bytes,
    service_max_concurrent_calls_allowed,
)
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    McpAuthType,
    McpCredentialScope,
    McpServerKind,
    ServiceContainerEndReason,
    ServiceLifecycle,
    ServiceNetworkAccess,
    ServiceRevisionStatus,
    ServiceRuntime,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.credentials import OauthToken
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaServer
from backend.db.models.services import (
    DeletedService,
    Service,
    ServiceRevision,
    ServiceSecret,
)
from backend.environments import helper_files as helper_rules
from backend.environments.definition_settings import dump_declaration, parse_declaration
from backend.environments.service_manifest import service_manifest
from backend.environments.service_tool_settings import ToolSetting, apply_settings
from backend.environments.service_validation import (
    ServiceDefinitionError,
    check_credential_guard,
    check_live_view,
    check_service_settings,
    default_lifecycle,
    default_max_warm_sessions,
    resolve_network_access,
    stdio_canonical,
    stdio_derived_packages,
    validate_service,
)
from backend.environments.stdio_mcp_spec import LaunchSpecError, parse_launch_spec
from backend.mcp_client.manifest import manifest_tools
from backend.oauth import discovery
from backend.sandbox_runner.client import SandboxRunnerError, SandboxRunnerRequestError
from backend.schemas.execution_environments import EnvironmentBuildResponse, EnvironmentFile
from backend.schemas.helper_files import HelperFileSummary
from backend.schemas.service_daemons import (
    ServiceDaemonDefinition,
    daemons_json,
    daemons_memory_mib,
)
from backend.schemas.service_stream import (
    ServiceStreamDefinition,
    stream_json,
    stream_tool_names,
    streaming_tools,
)
from backend.schemas.tool_services import (
    ServiceBuildResponse,
    ServiceBuildSummary,
    ServiceContainerService,
    ServiceContainerStopResponse,
    ServiceContainerSummary,
    ServiceCreate,
    ServiceDaemonsResponse,
    ServiceDaemonsRestartResponse,
    ServiceLaunch,
    ServiceLaunchConfigFile,
    ServicePatch,
    ServiceRefusal,
    ServiceResponse,
    ServiceRevisionResponse,
    ServiceRevisionSummary,
    ServiceSessionSummary,
    ServiceSessionUser,
    ServiceSourceWarning,
    ServiceStatusResponse,
    ServiceStorageDeleteResponse,
    ServiceToolResponse,
)
from backend.services import (
    definition_settings,
    environment_builds,
    sandbox_runners,
    sandbox_sizes,
    service_containers,
    service_daemon_status,
    service_forget,
    service_revisions,
    service_secrets,
    service_sessions,
    service_storage,
    service_tool_settings,
    service_versions,
)
from backend.services._mcp_oauth_setup import (
    StoredOAuth,
    TypedOAuth,
    apply_plan,
    plan_oauth_save,
    tokens_invalidated_by,
    write_plan_secret,
)
from backend.services._personal_skills_cascade import (
    cascade_or_raise_on_personal_skills_for_server,
)
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.definition_imports import (
    ImportRecord,
    provenance_for,
    record_import,
    updates_for,
)
from backend.services.environment_builds import ImageState, image_states, queue_build
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.execution_environments import remove_server_images
from backend.services.service_revisions import RevisionState, queue_revision, revision_states
from backend.services.tool_source_names import (
    check_display_name_free,
    raise_on_display_name_conflict,
)
from backend.telemetry.writer import write_admin_action

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_TABLES = ["mcp_servers", "services"]
_NOT_FOUND = "Service not found"
_REVISION_NOT_FOUND = "Revision not found"

#: What a save, an enable and a publish say while an OAuth service has no client yet
#: (an imported definition never carries one).
OAUTH_CLIENT_MISSING_MESSAGE = (
    "This service has no OAuth client yet: enter the client id and secret on the Auth tab first."
)
_AUTH_FIELDS = (
    "auth_type",
    "credential_scope",
    "credential_scheme",
    "credential_header",
    "oauth_authorize_url",
    "oauth_token_url",
    "oauth_scopes",
    "oauth_client_id",
    "oauth_client_secret",
)

#: The auth types a service can use. ``none`` is stored as NULL.
_SERVICE_AUTH_TYPES = (McpAuthType.STATIC_API_KEY, McpAuthType.OAUTH)


def _refusal(exc: ServiceDefinitionError) -> ValidationError:
    return ValidationError(
        exc.message,
        detail=ServiceRefusal(code=exc.code, field=exc.field, message=exc.message).model_dump(),
    )


# --- auth -------------------------------------------------------------------------------


def _normalise_auth_type(auth_type: str | None) -> str | None:
    """``none`` is no auth (stored NULL); anything but the two supported types
    is refused."""
    if auth_type is None or auth_type == McpAuthType.NONE:
        return None
    if auth_type not in _SERVICE_AUTH_TYPES:
        raise ServiceDefinitionError(
            "auth_type_unsupported",
            "auth_type",
            "A service uses no auth, 'static_api_key' (each employee's own credential) or 'oauth'.",
        )
    return str(auth_type)


def _check_static_scope(auth_type: str | None, credential_scope: str) -> None:
    if auth_type == McpAuthType.STATIC_API_KEY and credential_scope != McpCredentialScope.PER_USER:
        raise ServiceDefinitionError(
            "shared_credential_unsupported",
            "credential_scope",
            "A service's credential is each employee's own: set credential_scope to "
            "'per_user'. A shared credential is not available yet.",
        )


def _check_oauth_inputs(
    *,
    authorize_url: str | None,
    token_url: str | None,
    client_id: str | None,
    require_client: bool = True,
) -> None:
    """An OAuth service names every endpoint and its client: there is no URL to
    discover them from. *require_client* is off only for an import:
    a definition never carries the client, the admin enters it after."""
    for field, value, code in (
        ("oauth_authorize_url", authorize_url, "oauth_authorize_url_required"),
        ("oauth_token_url", token_url, "oauth_token_url_required"),
        ("oauth_client_id", client_id, "oauth_client_id_required"),
    ):
        if field == "oauth_client_id" and not require_client:
            continue
        if not (value and value.strip()):
            raise ServiceDefinitionError(
                code,  # type: ignore[arg-type]
                field,
                f"A service with OAuth needs {field} (nothing is discovered for a service).",
            )
    for field, url in (("oauth_authorize_url", authorize_url), ("oauth_token_url", token_url)):
        try:
            discovery.check_url(url or "", field)
        except discovery.OAuthDiscoveryError as exc:
            raise ServiceDefinitionError("oauth_url_invalid", field, str(exc)) from exc


# --- reading ------------------------------------------------------------------------------


def _tool_responses(
    stored: Any,
    settings: dict[str, ToolSetting] | None = None,
    *,
    stream: Mapping[str, Any] | None = None,
    live_views: Mapping[str, bool | None] | None = None,
) -> list[ServiceToolResponse]:
    """The stored tools as the response carries them. A malformed stored entry
    is skipped: a read must not 500 on JSON the extraction job wrote. *settings*: a stdio
    MCP service's live per-tool settings - the tool then reads with its
    effective flags, its switch and the overrides beside the server's own flags. *stream*: the
    version's stored live view definition and *live_views*: a code service's admin switches by
    tool name - which tools stream now (``streaming_tools``)."""
    by_definition = set(stream_tool_names(stream))
    streaming = streaming_tools(by_definition, live_views or {})
    if settings is not None:
        stored = apply_settings(stored if isinstance(stored, list) else [], settings)
    tools = []
    for item in stored if isinstance(stored, list) else []:
        if (
            isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and isinstance(item.get("input_schema"), dict)
        ):
            tools.append(
                ServiceToolResponse(
                    name=item["name"],
                    description=item.get("description")
                    if isinstance(item.get("description"), str)
                    else "",
                    input_schema=item["input_schema"],
                    read_only=bool(item.get("read_only")),
                    destructive=bool(item.get("destructive")),
                    enabled=item.get("enabled", True) is not False,
                    read_only_override=item.get("read_only_override"),
                    destructive_override=item.get("destructive_override"),
                    description_override=item.get("description_override"),
                    server_description=item.get("server_description"),
                    server_read_only=item.get("server_read_only"),
                    server_destructive=item.get("server_destructive"),
                    streams=item["name"] in streaming,
                    live_view_override=(live_views or {}).get(item["name"]),
                    streams_by_definition=item["name"] in by_definition,
                )
            )
    return tools


def _launch_of(service: Service) -> ServiceLaunch | None:
    """The parsed launch spec of a stdio MCP service (None for any other, or a source that
    does not parse)."""
    if service.runtime != ServiceRuntime.STDIO_MCP:
        return None
    try:
        spec = parse_launch_spec(service.source)
    except LaunchSpecError:
        return None
    config = spec.config_file
    return ServiceLaunch(
        package=spec.package,
        command=spec.command,
        env=dict(spec.env),
        config_file=(
            ServiceLaunchConfigFile(
                template=config.template,
                filename=config.filename,
                path_in_env=config.path_in_env,
                arg_placeholder=config.arg_placeholder,
            )
            if config is not None
            else None
        ),
    )


def _revision_summary(row: Any) -> ServiceRevisionSummary:
    return ServiceRevisionSummary(
        id=row.id,
        service_id=row.service_id,
        number=row.number,
        source_hash=row.source_hash,
        image_hash=row.image_hash,
        runtime=row.runtime,
        status=row.status,
        error=row.error,
        requested_by=row.requested_by,
        created_at=row.created_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
        published_at=row.published_at,
        published_by=row.published_by,
        published_automatically=row.published_automatically,
    )


async def _with_publisher_names(
    db: AsyncSession, summaries: list[ServiceRevisionSummary]
) -> list[ServiceRevisionSummary]:
    """The summaries with the display name of whoever published each version."""
    ids = {s.published_by for s in summaries if s.published_by is not None}
    if not ids:
        return summaries
    names = dict(
        (await db.execute(select(User.id, User.display_name).where(User.id.in_(ids)))).all()
    )
    return [
        s.model_copy(update={"published_by_name": names.get(s.published_by)})
        if s.published_by is not None
        else s
        for s in summaries
    ]


def _build_summary(summary: Any) -> ServiceBuildSummary:
    """The environments' build summary (its ``environment_id`` is the server's
    id) as the service API's."""
    data = summary.model_dump()
    data["service_id"] = data.pop("environment_id")
    return ServiceBuildSummary(**data)


def _build_response(build: EnvironmentBuildResponse) -> ServiceBuildResponse:
    data = build.model_dump(exclude={"python_enabled", "node_enabled"})
    data["service_id"] = data.pop("environment_id")
    return ServiceBuildResponse(**data)


def _has_unpublished_changes(service: Service, revisions: RevisionState) -> bool:
    """Whether a save is waiting for Publish: nothing is published, or the
    published revision froze a different source or image than the service has now."""
    published = revisions.published
    if published is None:
        return True
    return (published.source_hash, published.image_hash) != service_revisions.current_hashes(
        service
    )


def _response(
    server: McpServer,
    service: Service,
    revisions: RevisionState,
    image: ImageState,
    missing_secrets: list[str],
    warnings: list[ServiceSourceWarning],
    tool_settings: dict[str, ToolSetting] | None = None,
    *,
    has_secrets: bool = False,
) -> ServiceResponse:
    stdio = service.runtime == ServiceRuntime.STDIO_MCP
    settings = tool_settings if stdio else None
    # A code service's live view switches (a stdio MCP service has no live view).
    live_views = (
        {name: s.live_view for name, s in (tool_settings or {}).items()} if not stdio else None
    )
    tools = _tool_responses(
        revisions.draft.tools if revisions.draft is not None else None,
        settings,
        stream=revisions.draft.stream if revisions.draft is not None else None,
        live_views=live_views,
    )
    published_tools = [
        t
        for t in _tool_responses(
            revisions.published.tools if revisions.published is not None else None,
            settings,
            stream=revisions.published.stream if revisions.published is not None else None,
            live_views=live_views,
        )
        if t.enabled
    ]
    manifest = service_manifest(t.model_dump() for t in published_tools)
    # The installed versions are those of the build a new sandbox would use.
    return ServiceResponse(
        id=server.id,
        display_name=server.display_name,
        enabled=server.enabled,
        runtime=service.runtime,
        source=service.source,
        launch=_launch_of(service),
        source_hash=service_revisions.source_hash(
            service.source,
            service.daemons,
            service.stream,
            service.helper_files,
            service.settings,
        ),
        settings=parse_declaration(service.settings),
        base_image=service.base_image,
        packages=list(service.packages or []),
        pip_packages=list(service.pip_packages or []),
        npm_packages=list(service.npm_packages or []),
        files=[EnvironmentFile(**f) for f in service.files or []],
        helper_files=[
            HelperFileSummary(**h) for h in helper_rules.summary(service.helper_files or [])
        ],
        allow_install_scripts=service.allow_install_scripts,
        network_allowlist=list(service.network_allowlist or []),
        network_access=service.network_access,
        call_timeout_seconds=service.call_timeout_seconds,
        max_concurrent_calls=service.max_concurrent_calls,
        memory_mib=service.memory_mib,
        cpus=service.cpus,
        call_nproc=service.call_nproc,
        storage_enabled=service.storage_enabled,
        storage_size_mb=service.storage_size_mb,
        daemons=service.daemons or None,
        stream=ServiceStreamDefinition.model_validate(service.stream) if service.stream else None,
        stream_max_fps=service.stream_max_fps,
        stream_max_frame_bytes=service.stream_max_frame_bytes,
        stream_daemon_safe=service.stream_daemon_safe,
        stream_needs_daemon_statement=(
            not stdio
            and (
                bool(service.daemons)
                or (revisions.published is not None and bool(revisions.published.daemons))
            )
        ),
        storage_used_bytes=service.storage_used_bytes,
        storage_locked=service.storage_locked,
        storage_measured_at=service.storage_measured_at,
        forget_user_hook=(
            service.runtime != ServiceRuntime.STDIO_MCP
            and revisions.published is not None
            and service_forget.HOOK_FORGET_USER in (revisions.published.hooks or [])
        ),
        max_concurrent_calls_allowed=service_max_concurrent_calls_allowed(service.memory_mib),
        call_memory_mib=service_call_memory_bytes(
            min(
                service.max_concurrent_calls,
                service_max_concurrent_calls_allowed(service.memory_mib),
            ),
            service.memory_mib,
        )
        // (1024 * 1024),
        idle_timeout_seconds=service.idle_timeout_seconds,
        max_lifetime_seconds=service.max_lifetime_seconds,
        lifecycle=service.lifecycle,
        lifecycle_options=lifecycle_options(service.runtime),
        session_idle_seconds=service.session_idle_seconds,
        session_max_lifetime_seconds=service.session_max_lifetime_seconds,
        max_warm_sessions=service.max_warm_sessions,
        max_warm_sessions_allowed=service_max_concurrent_calls_allowed(service.memory_mib),
        auth_type=server.auth_type,
        credential_scope=server.credential_scope,
        credential_scheme=server.credential_scheme,
        credential_header=server.credential_header,
        oauth_authorize_url=server.oauth_authorize_url,
        oauth_token_url=server.oauth_token_url,
        oauth_scopes=list(server.oauth_scopes) if server.oauth_scopes is not None else None,
        oauth_client_id=server.oauth_client_id,
        has_oauth_client_secret=server.has_oauth_client_secret,
        tools=tools,
        draft_revision=(
            _revision_summary(revisions.draft) if revisions.draft is not None else None
        ),
        using_previous_revision=revisions.using_previous,
        latest_revision=(
            _revision_summary(revisions.latest) if revisions.latest is not None else None
        ),
        published_revision=(
            _revision_summary(revisions.published) if revisions.published is not None else None
        ),
        published_at=service.published_at if revisions.published is not None else None,
        published_by=service.published_by if revisions.published is not None else None,
        manifest_tool_names=[t["name"] for t in manifest_tools(manifest)],
        has_unpublished_changes=_has_unpublished_changes(service, revisions),
        missing_secrets=missing_secrets,
        has_secrets=has_secrets,
        source_warnings=warnings,
        image_hash=image.image_hash,
        image_status=image.status,
        latest_build=_build_summary(image.latest) if image.latest is not None else None,
        installed=image.installed,
        created_at=service.created_at,
        updated_at=service.updated_at,
    )


async def _load_or_404(
    db: AsyncSession, service_id: UUID, *, lock: bool = False
) -> tuple[McpServer, Service]:
    """The server and its sidecar. *lock*: ``FOR UPDATE`` on both, re-read from
    the committed state, so a save hashes what the last writer committed (two
    concurrent saves cannot each freeze the other's stale half)."""
    if lock:
        service = (
            await db.execute(
                select(Service)
                .where(Service.id == service_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        server = (
            (
                await db.execute(
                    select(McpServer)
                    .where(McpServer.id == service_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if service is not None
            else None
        )
    else:
        service = await db.get(Service, service_id)
        server = await db.get(McpServer, service_id) if service is not None else None
    if service is None or server is None or server.kind != McpServerKind.SERVICE:
        raise NotFoundError(_NOT_FOUND)
    return server, service


async def _secret_names(db: AsyncSession, services: list[Service]) -> dict[UUID, set[str]]:
    """Per service, the names of its stored secrets."""
    have: dict[UUID, set[str]] = {s.id: set() for s in services}
    if not services:
        return have
    result = await db.execute(
        select(ServiceSecret.service_id, ServiceSecret.name).where(
            ServiceSecret.service_id.in_([s.id for s in services])
        )
    )
    for service_id, name in result.all():
        have[service_id].add(name)
    return have


def _missing_secrets(services: list[Service], have: dict[UUID, set[str]]) -> dict[UUID, list[str]]:
    """Per service, the secret names its draft source reads that have no value."""
    return {
        s.id: [
            name
            for name in service_secrets.referenced_names(s.source, s.runtime)
            if name not in have[s.id]
        ]
        for s in services
    }


async def _source_warnings(service: Service) -> list[ServiceSourceWarning]:
    values = await service_secrets.load_values(service.id)
    return [
        ServiceSourceWarning(line=w.line, kind=w.kind, message=w.message)  # type: ignore[arg-type]
        for w in service_secrets.source_warnings(service.source, values, service.runtime)
    ]


async def _full_response(db: AsyncSession, server: McpServer, service: Service) -> ServiceResponse:
    revisions = await revision_states(db, [service])
    images = await image_states(db, [service])
    have = await _secret_names(db, [service])
    missing = _missing_secrets([service], have)
    settings = await service_tool_settings.load_many(db, [service.id])
    response = _response(
        server,
        service,
        revisions[service.id],
        images[service.id],
        missing[service.id],
        await _source_warnings(service),
        settings[service.id],
        has_secrets=bool(have[service.id]),
    )
    provenance = await provenance_for(db, [service.id])
    response.imported_from = provenance.get(service.id)
    response.update_available = (await updates_for(db, provenance)).get(service.id)
    refs = await sandbox_runners.runner_refs(db, [service.runner_id])
    response.runner_id = service.runner_id
    response.runner = refs[service.runner_id]
    _set_pending_forgets(response, (await service_forget.pending_for_services(db, [service.id])))
    response.needs_setup = bool(await definition_settings.needs_setup_ids([service.id]))
    return response


def _set_pending_forgets(
    response: ServiceResponse, pending: dict[UUID, service_forget.PendingForgets]
) -> None:
    found = pending.get(response.id)
    if found is not None:
        response.pending_forget_jobs = found.count
        response.forget_user_last_error = found.last_error
        response.forget_jobs_without_hook = found.parked_no_hook


async def list_services() -> list[ServiceResponse]:
    """Every service, by display name."""
    async with session() as db:
        result = await db.execute(
            select(McpServer, Service)
            .join(Service, Service.id == McpServer.id)
            .order_by(func.lower(McpServer.display_name), McpServer.id)
        )
        rows = result.all()
        services = [service for _, service in rows]
        revisions = await revision_states(db, services)
        images = await image_states(db, services)
        have = await _secret_names(db, services)
        missing = _missing_secrets(services, have)
        settings = await service_tool_settings.load_many(db, [s.id for s in services])
        provenance = await provenance_for(db, [s.id for s in services])
        updates = await updates_for(db, provenance)
        responses = [
            _response(
                server,
                service,
                revisions[service.id],
                images[service.id],
                missing[service.id],
                [],  # the list does not decrypt every service's secrets; the page reads one
                settings[service.id],
                has_secrets=bool(have[service.id]),
            )
            for server, service in rows
        ]
        refs = await sandbox_runners.runner_refs(db, [service.runner_id for service in services])
        for response, service in zip(responses, services, strict=True):
            response.imported_from = provenance.get(response.id)
            response.update_available = updates.get(response.id)
            response.runner_id = service.runner_id
            response.runner = refs[service.runner_id]
        pending = await service_forget.pending_for_services(db, [s.id for s in services])
        for response in responses:
            _set_pending_forgets(response, pending)
        waiting = await definition_settings.needs_setup_ids([r.id for r in responses])
        for response in responses:
            response.needs_setup = response.id in waiting
        return responses


async def get_service(service_id: UUID) -> ServiceResponse:
    """One service. Raises ``NotFoundError`` when there is none with this id
    (including the id of an MCP server of another kind)."""
    async with session() as db:
        server, service = await _load_or_404(db, service_id)
        return await _full_response(db, server, service)


# --- writing --------------------------------------------------------------------------------


def _audit_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """A save's fields for its audit row: never the client secret, and the
    (up to 256 KiB) source as its hash and size. ``source_hash`` is the revision's own hash
    (``service_revisions.source_hash``: the code AND the daemons the row carries, as
    ``daemons_json``), the same value every audit row of a service names."""
    out = {
        k: v
        for k, v in fields.items()
        if k not in {"oauth_client_secret", "source", "helper_files"}
    }
    if fields.get("helper_files"):
        # Never the content: each file's path, size, sha256 and executable flag.
        out["helper_files"] = helper_rules.audit_summary(fields["helper_files"])
    if "source" in fields:
        out["source_hash"] = service_revisions.source_hash(
            fields["source"],
            fields.get("daemons"),
            fields.get("stream"),
            fields.get("helper_files"),
            fields.get("settings"),
        )
        out["source_bytes"] = len(fields["source"].encode())
    return out


def stdio_fields(
    runtime: str, source: str, pip_packages: list[str], npm_packages: list[str]
) -> tuple[str, list[str], list[str]]:
    """The (source, pip, npm) a service is stored with. A stdio MCP service stores its launch spec
    in canonical form and the one package the spec names in
    the pip / npm list the image build reads (never typed: ``package_lists_derived``);
    every other runtime is stored as given. ``ServiceDefinitionError`` for a refused
    spec."""
    if runtime != ServiceRuntime.STDIO_MCP:
        return source, pip_packages, npm_packages
    pip, npm = stdio_derived_packages(source, pip_packages, npm_packages)
    return stdio_canonical(source), pip, npm


def lifecycle_options(runtime: str) -> list[str]:
    """The lifecycles a service of *runtime* may be set to: a runtime that serves sessions
    both, any other only a fresh process per call."""
    if runtime in SERVICE_SESSION_RUNTIMES:
        return [ServiceLifecycle.PER_CALL.value, ServiceLifecycle.PER_USER.value]
    return [ServiceLifecycle.PER_CALL.value]


def lifecycle_fields(body: ServiceCreate) -> dict[str, Any]:
    """The lifecycle settings a NEW service is created with (a create body's unset ones
    resolved to the runtime's defaults): the keyword arguments of ``validate_service`` and
    the ``Service`` columns alike."""
    return {
        "lifecycle": body.lifecycle or default_lifecycle(body.runtime),
        "session_idle_seconds": body.session_idle_seconds,
        "session_max_lifetime_seconds": body.session_max_lifetime_seconds,
        "max_warm_sessions": (
            body.max_warm_sessions
            if body.max_warm_sessions is not None
            else default_max_warm_sessions(body.memory_mib)
        ),
    }


class ValidatedCreate(NamedTuple):
    display_name: str
    allowlist: list[str]
    auth_type: str | None
    network_access: str


def validate_create(
    body: ServiceCreate, *, defer_oauth_client: bool = False, declared_secrets: int = 0
) -> ValidatedCreate:
    """Every rule a create applies before it writes, without writing: returns the
    trimmed display name, the canonical network allowlist, the normalised auth
    type and the network access. Raises ``ValidationError`` (422, structured). Preview of
    a definition runs exactly this. *declared_secrets*: how many secret names a definition
    declares (the credential guard counts them: a ``public_web`` service has none)."""
    display_name = body.display_name.strip()
    try:
        source, pip_packages, npm_packages = stdio_fields(
            body.runtime, body.source, body.pip_packages, body.npm_packages
        )
        allowlist = validate_service(
            display_name=display_name,
            runtime=body.runtime,
            source=source,
            base_image=body.base_image,
            packages=body.packages,
            pip_packages=pip_packages,
            npm_packages=npm_packages,
            files=[f.model_dump() for f in body.files],
            helper_files=[h.model_dump() for h in body.helper_files],
            network_allowlist=body.network_allowlist,
            network_access=body.network_access,
            call_timeout_seconds=body.call_timeout_seconds,
            max_concurrent_calls=body.max_concurrent_calls,
            memory_mib=body.memory_mib,
            call_nproc=body.call_nproc,
            storage_size_mb=body.storage_size_mb,
            idle_timeout_seconds=body.idle_timeout_seconds,
            max_lifetime_seconds=body.max_lifetime_seconds,
            **lifecycle_fields(body),
            stream_max_fps=body.stream_max_fps,
            stream_max_frame_bytes=body.stream_max_frame_bytes,
        )
        check_live_view(
            runtime=body.runtime,
            streams=stream_json(body.stream) is not None,
            has_daemons=bool(body.daemons),
            daemon_safe=body.stream_daemon_safe,
        )
        network_access = resolve_network_access(body.network_access, allowlist)
        check_service_settings(
            runtime=body.runtime,
            network_access=network_access,
            settings=dump_declaration(body.settings),
        )
        auth_type = _normalise_auth_type(body.auth_type)
        check_credential_guard(
            network_access,
            auth_type=auth_type,
            has_secrets=declared_secrets > 0,
            field="network_access",
        )
        _check_static_scope(auth_type, body.credential_scope)
        if auth_type == McpAuthType.OAUTH:
            _check_oauth_inputs(
                authorize_url=body.oauth_authorize_url,
                token_url=body.oauth_token_url,
                client_id=body.oauth_client_id,
                require_client=not defer_oauth_client,
            )
    except ServiceDefinitionError as exc:
        raise _refusal(exc) from exc
    return ValidatedCreate(display_name, allowlist, auth_type, network_access)


async def create_service(
    actor: Actor,
    body: ServiceCreate,
    *,
    provenance: ImportRecord | None = None,
    defer_oauth_client: bool = False,
    declared_secrets: int = 0,
) -> ServiceResponse:
    """Create the ``mcp_servers`` row and its sidecar, queue the first image
    build and revision, all in one transaction, and write the audit row.
    Raises ``ValidationError`` (422, structured) on a refused definition,
    ``ConflictError`` (409) when the display name is taken by any tool source.

    *provenance*: the definition this was imported from, recorded
    in the same transaction. *defer_oauth_client*: an OAuth service is created with
    its endpoints and no client (a definition never carries one); the admin enters
    the client id and secret afterwards."""
    display_name, allowlist, auth_type, network_access = validate_create(
        body, defer_oauth_client=defer_oauth_client, declared_secrets=declared_secrets
    )
    try:
        stored_source, stored_pip, stored_npm = stdio_fields(
            body.runtime, body.source, body.pip_packages, body.npm_packages
        )
    except ServiceDefinitionError as exc:  # validate_create passed: unreachable
        raise _refusal(exc) from exc

    server_id = uuid4()
    plan = None
    if auth_type == McpAuthType.OAUTH and not defer_oauth_client:
        # Every endpoint is explicit, so this fetches nothing; it still applies
        # the shared rules (https in production, a client secret).
        plan = await plan_oauth_save(
            server_id=server_id,
            display_name=display_name,
            base_url=None,
            public_url=None,
            stored=StoredOAuth(),
            typed=TypedOAuth(
                authorize_url=body.oauth_authorize_url,
                token_url=body.oauth_token_url,
                scopes=body.oauth_scopes,
                client_id=body.oauth_client_id,
                client_secret=body.oauth_client_secret,
            ),
        )
    async with session() as db:
        await check_display_name_free(db, display_name)
        await sandbox_runners.check_choice(db, body.runner_id)
        # Refuse CPUs or memory the runner it will run on cannot give.
        await sandbox_sizes.check_service_size(
            db,
            name=display_name,
            runner_choice=body.runner_id,
            cpus=body.cpus,
            memory_mib=body.memory_mib + daemons_memory_mib(body.daemons),
        )

        now = datetime.now(UTC)
        server = McpServer(
            id=server_id,
            display_name=display_name,
            base_url=None,
            kind=McpServerKind.SERVICE,
            auth_type=auth_type,
            credential_scope=(
                body.credential_scope
                if auth_type == McpAuthType.STATIC_API_KEY
                else McpCredentialScope.SHARED
            ),
            credential_scheme=body.credential_scheme,
            credential_header=body.credential_header,
            enabled=body.enabled,
            capability_manifest=None,
            manifest_refreshed_at=now,
        )
        if plan is not None:
            apply_plan(server, plan)
        elif auth_type == McpAuthType.OAUTH:
            # Deferred client: the endpoints now, the client id and secret later.
            server.oauth_authorize_url = body.oauth_authorize_url
            server.oauth_token_url = body.oauth_token_url
            server.oauth_scopes = body.oauth_scopes
        try:
            async with db.begin_nested():
                db.add(server)
                await db.flush()  # the server id is the sidecar's id
        except IntegrityError as e:
            raise_on_display_name_conflict(e)
        if plan is not None:
            await write_plan_secret(db, server_id, plan)

        service = Service(
            id=server_id,
            runner_id=body.runner_id,
            runtime=body.runtime,
            source=stored_source,
            base_image=body.base_image,
            packages=list(body.packages),
            pip_packages=list(stored_pip),
            npm_packages=list(stored_npm),
            files=[f.model_dump() for f in body.files],
            helper_files=helper_rules.check_helpers([h.model_dump() for h in body.helper_files]),
            allow_install_scripts=body.allow_install_scripts,
            network_allowlist=allowlist,
            network_access=network_access,
            call_timeout_seconds=body.call_timeout_seconds,
            max_concurrent_calls=body.max_concurrent_calls,
            memory_mib=body.memory_mib,
            cpus=body.cpus,
            call_nproc=body.call_nproc,
            storage_enabled=body.storage_enabled,
            storage_size_mb=body.storage_size_mb,
            daemons=daemons_json(body.daemons),
            stream=stream_json(body.stream),
            settings=dump_declaration(body.settings),
            stream_max_fps=body.stream_max_fps,
            stream_max_frame_bytes=body.stream_max_frame_bytes,
            stream_daemon_safe=body.stream_daemon_safe,
            idle_timeout_seconds=body.idle_timeout_seconds,
            max_lifetime_seconds=body.max_lifetime_seconds,
            **lifecycle_fields(body),
        )
        db.add(service)
        await db.flush()
        build_id = (await queue_build(db, service, actor.id)).id
        first_revision = await queue_revision(db, service, actor.id)
        revision_id = first_revision.id
        revision_number = first_revision.number
        if provenance is not None:
            await record_import(
                db,
                provenance,
                server_id=server_id,
                service_revision_id=revision_id,
                actor_id=actor.id,
            )
        await db.commit()
        await db.refresh(server)
        await db.refresh(service)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SERVICE_CREATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "service_id": str(server_id),
                "runner": await sandbox_runners.runner_label(db, body.runner_id),
                **_audit_fields(
                    {
                        **body.model_dump(exclude={"runner_id"}),
                        "network_access": network_access,
                        "source": stored_source,
                        "daemons": daemons_json(body.daemons),
                        "stream": stream_json(body.stream),
                        "settings": dump_declaration(body.settings),
                        "pip_packages": stored_pip,
                        "npm_packages": stored_npm,
                    }
                ),
                "display_name": display_name,
                "build_id": str(build_id),
                "revision_id": str(revision_id),
                "revision_number": revision_number,
            },
            tables_written=[*_TABLES, "environment_builds", "service_revisions"],
        )
        return await _full_response(db, server, service)


def _effective_network_access(service: Service, changes: dict[str, Any]) -> str:
    """The network access after a patch. Sent: that. Not sent but the allowlist is: derived
    from it (entries -> ``allowlist``, none -> ``none``), the earlier meaning of an allowlist
    save, except on a ``public_web`` service, which stays one so an allowlist sent to it is
    refused rather than quietly turning it into another mode. Neither: unchanged."""
    if "network_access" in changes:
        return str(changes["network_access"])
    if "network_allowlist" in changes and service.network_access != ServiceNetworkAccess.PUBLIC_WEB:
        return resolve_network_access(None, list(changes["network_allowlist"]))
    return str(service.network_access)


async def _check_update_guard(
    db: Any, service_id: UUID, access: str, auth_type: str | None, changes: dict[str, Any]
) -> None:
    """The credential guard on a save, under the service row lock ``update_service`` holds:
    the refusal is addressed to the field the save changed."""
    if access != ServiceNetworkAccess.PUBLIC_WEB:
        return
    has_secrets = (
        await db.execute(
            select(func.count())
            .select_from(ServiceSecret)
            .where(ServiceSecret.service_id == service_id)
        )
    ).scalar_one() > 0
    field = "network_access" if "network_access" in changes else "auth_type"
    check_credential_guard(access, auth_type=auth_type, has_secrets=has_secrets, field=field)


async def update_service(
    actor: Actor,
    service_id: UUID,
    body: ServicePatch,
    *,
    provenance: ImportRecord | None = None,
    helper_edit: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
) -> ServiceResponse:
    """Apply the fields *body* carries after validating the merged definition,
    queue a build when the image hash changed and a revision when the source or
    the image hash did, and write the audit row.

    *helper_edit*: a change to the helper files made on the list as it is when this update
    reads the (locked) service, so two edits of different files never overwrite each other; it
    takes the stored list and returns the new one. It replaces ``body.helper_files``.

    *provenance*: an update from a newer version of the record's
    definition - its ``definition_imports`` row (``action='update'``) is written in
    this very transaction, pointing at the revision the save queued (None when the
    code and image were already those).

    Raises ``NotFoundError`` (404), or ``ValidationError`` (422, structured)
    with nothing written."""
    async with session() as db:
        server, service = await _load_or_404(db, service_id, lock=True)
        sent = body.model_dump(exclude_unset=True)
        # A field sent as null means "unchanged" (every field is optional) - except the runner
        # where null is "follow the default runner".
        changes: dict[str, Any] = {
            k: v
            for k, v in sent.items()
            if v is not None and k not in ("runner_id", "cpus", "daemons", "stream")
        }
        if helper_edit is not None:
            changes["helper_files"] = helper_edit([dict(h) for h in service.helper_files or []])
        if "settings" in changes:
            # Stored canonical (None: none); an empty list removes the declaration.
            changes["settings"] = dump_declaration(parse_declaration(changes["settings"]))
        runner_sent = "runner_id" in sent
        # The CPUs too: an explicit null clears them (the runner's default).
        cpus_sent = "cpus" in sent
        # The daemons too: an explicit null removes them all.
        daemons_sent = "daemons" in sent
        # The live view's tools likewise: an explicit null removes them.
        stream_sent = "stream" in sent
        if "runtime" in sent:
            raise _refusal(
                ServiceDefinitionError(
                    "runtime_immutable",
                    "runtime",
                    f"A service's runtime ({service.runtime}) is fixed when it is created and "
                    "cannot be changed: create a new service for the other runtime.",
                )
            )

        def effective(field: str, current: Any) -> Any:
            return changes.get(field, current)

        was_oauth = server.auth_type == McpAuthType.OAUTH
        new_access = _effective_network_access(service, changes)
        try:
            if service.runtime == ServiceRuntime.STDIO_MCP:
                # The launch spec is stored canonical, its one package derived into the
                # lists the image build reads (a typed non-empty list is refused).
                typed_pip, typed_npm = (
                    changes.get("pip_packages") or [],
                    changes.get("npm_packages") or [],
                )
                new_source, new_pip, new_npm = stdio_fields(
                    service.runtime, effective("source", service.source), typed_pip, typed_npm
                )
                for field, value, current in (
                    ("source", new_source, service.source),
                    ("pip_packages", new_pip, list(service.pip_packages or [])),
                    ("npm_packages", new_npm, list(service.npm_packages or [])),
                ):
                    if value != current:
                        changes[field] = value
                    else:
                        changes.pop(field, None)
            allowlist = validate_service(
                display_name=effective("display_name", server.display_name),
                runtime=service.runtime,
                source=effective("source", service.source),
                base_image=effective("base_image", service.base_image),
                packages=effective("packages", list(service.packages or [])),
                pip_packages=effective("pip_packages", list(service.pip_packages or [])),
                npm_packages=effective("npm_packages", list(service.npm_packages or [])),
                files=effective("files", list(service.files or [])),
                helper_files=effective("helper_files", list(service.helper_files or [])),
                network_allowlist=effective(
                    "network_allowlist", list(service.network_allowlist or [])
                ),
                network_access=new_access,
                call_timeout_seconds=effective(
                    "call_timeout_seconds", service.call_timeout_seconds
                ),
                max_concurrent_calls=effective(
                    "max_concurrent_calls", service.max_concurrent_calls
                ),
                idle_timeout_seconds=effective(
                    "idle_timeout_seconds", service.idle_timeout_seconds
                ),
                max_lifetime_seconds=effective(
                    "max_lifetime_seconds", service.max_lifetime_seconds
                ),
                # Judged only when this save CHANGES the count: a service saved before
                # the per-call memory floor existed stays editable (its calls are
                # clamped at run time and its page warns).
                memory_mib=effective("memory_mib", service.memory_mib),
                call_nproc=effective("call_nproc", service.call_nproc),
                storage_size_mb=effective("storage_size_mb", service.storage_size_mb),
                check_memory_share=(
                    changes.get("max_concurrent_calls", service.max_concurrent_calls)
                    != service.max_concurrent_calls
                    or changes.get("memory_mib", service.memory_mib) != service.memory_mib
                ),
                lifecycle=effective("lifecycle", service.lifecycle),
                session_idle_seconds=effective(
                    "session_idle_seconds", service.session_idle_seconds
                ),
                session_max_lifetime_seconds=effective(
                    "session_max_lifetime_seconds", service.session_max_lifetime_seconds
                ),
                max_warm_sessions=effective("max_warm_sessions", service.max_warm_sessions),
                # The same stance as the concurrent calls above.
                check_warm_sessions_share=(
                    changes.get("lifecycle", service.lifecycle) != service.lifecycle
                    or changes.get("max_warm_sessions", service.max_warm_sessions)
                    != service.max_warm_sessions
                    or changes.get("memory_mib", service.memory_mib) != service.memory_mib
                ),
                stream_max_fps=effective("stream_max_fps", service.stream_max_fps),
                stream_max_frame_bytes=effective(
                    "stream_max_frame_bytes", service.stream_max_frame_bytes
                ),
            )
            if stream_sent or daemons_sent or "stream_daemon_safe" in changes:
                # The live view with daemons needs the statement; judged on the draft this save
                # leaves AND the published version, the admin's per-tool switches applied.
                try:
                    await service_tool_settings.check_live_view_rule(
                        db,
                        service,
                        daemons=body.daemons if daemons_sent else service.daemons,
                        stream=stream_json(body.stream) if stream_sent else service.stream,
                        daemon_safe=changes.get("stream_daemon_safe", service.stream_daemon_safe),
                    )
                except ServiceDefinitionError as exc:
                    raise _refusal(exc) from exc
            new_auth_type = (
                _normalise_auth_type(changes["auth_type"])
                if "auth_type" in changes
                else server.auth_type
            )
            await _check_update_guard(db, service_id, new_access, new_auth_type, changes)
            check_service_settings(
                runtime=service.runtime,
                network_access=new_access,
                settings=effective("settings", service.settings),
            )
            if new_auth_type == McpAuthType.STATIC_API_KEY:
                # Switching to a credential: the service default is each employee's own.
                default_scope = (
                    server.credential_scope
                    if server.auth_type == McpAuthType.STATIC_API_KEY
                    else McpCredentialScope.PER_USER
                )
                new_scope = effective("credential_scope", default_scope)
                _check_static_scope(new_auth_type, new_scope)
            else:
                new_scope = McpCredentialScope.SHARED
            if new_auth_type == McpAuthType.OAUTH:
                client_id = effective("oauth_client_id", server.oauth_client_id)
                # An imported OAuth service has no client yet: a save that does not touch
                # auth is fine (it stays disabled and unpublished); enabling is not.
                deferred = (
                    was_oauth
                    and not server.oauth_client_id
                    and not any(f in changes for f in _AUTH_FIELDS)
                )
                _check_oauth_inputs(
                    authorize_url=effective("oauth_authorize_url", server.oauth_authorize_url),
                    token_url=effective("oauth_token_url", server.oauth_token_url),
                    client_id=client_id,
                    require_client=not deferred,
                )
                if changes.get("enabled") is True and not (client_id and client_id.strip()):
                    raise ServiceDefinitionError(
                        "oauth_client_id_required", "enabled", OAUTH_CLIENT_MISSING_MESSAGE
                    )
        except ServiceDefinitionError as exc:
            raise _refusal(exc) from exc

        plan = None
        snapshot = None
        oauth_fields = (
            "oauth_authorize_url",
            "oauth_token_url",
            "oauth_scopes",
            "oauth_client_id",
            "oauth_client_secret",
        )
        if new_auth_type == McpAuthType.OAUTH and (
            not was_oauth or any(field in changes for field in oauth_fields)
        ):
            # StoredOAuth carries the oauth_discovered_* provenance of a native
            # server; a service never has any, so the planner only merges.
            snapshot = StoredOAuth.of(server) if was_oauth else StoredOAuth()
            plan = await plan_oauth_save(
                server_id=service_id,
                display_name=effective("display_name", server.display_name),
                base_url=None,
                public_url=None,
                stored=snapshot,
                typed=TypedOAuth(
                    authorize_url=changes.get("oauth_authorize_url"),
                    token_url=changes.get("oauth_token_url"),
                    scopes=changes.get("oauth_scopes"),
                    client_id=changes.get("oauth_client_id"),
                    client_secret=changes.get("oauth_client_secret"),
                ),
            )

        hashes_before = service_revisions.current_hashes(service)
        helper_files_before = helper_rules.audit_summary(service.helper_files or [])
        if "helper_files" in changes:
            # Stored in its normal form (sorted by path).
            changes["helper_files"] = helper_rules.check_helpers(
                changes["helper_files"], reserved=helper_rules.reserved_for_runtime(service.runtime)
            )
        daemons_before = service.daemons
        image_before = hashes_before[1]
        source_before = service.source
        now = datetime.now(UTC)
        # The runner: the choice changing is audited; the runner it resolves to
        # changing ends the warm containers on the old one and builds the image on the new one.
        moved_to: UUID | None = None
        moved = False
        runner_audit: dict[str, Any] | None = None
        runner_moving = runner_sent and sent["runner_id"] != service.runner_id
        if runner_moving:
            await sandbox_runners.check_choice(db, sent["runner_id"])
        if cpus_sent or "memory_mib" in changes or daemons_sent or runner_moving:
            # CPUs or memory above the runner it will run on (a new value, or a move to a runner
            # that cannot give the ones it has) is refused, never clamped.
            await sandbox_sizes.check_service_size(
                db,
                name=changes.get("display_name", server.display_name).strip(),
                runner_choice=sent["runner_id"] if runner_sent else service.runner_id,
                cpus=sent["cpus"] if cpus_sent else service.cpus,
                # The container the runner must hold: the larger of the draft's daemons (what a
                # publish would run) and the published revision's (what runs now).
                memory_mib=changes.get("memory_mib", service.memory_mib)
                + max(
                    daemons_memory_mib(body.daemons if daemons_sent else service.daemons),
                    daemons_memory_mib(await service_revisions.published_daemons(db, service)),
                ),
            )
        storage_before = (service.storage_enabled, service.storage_size_mb)
        old_volume_runner: UUID | None = None
        old_volume = False
        if runner_moving:
            old_effective = await sandbox_runners.effective_runner_id(db, service.runner_id)
            new_effective = await sandbox_runners.effective_runner_id(db, sent["runner_id"])
            if old_effective != new_effective:
                # The data folder is on the old runner's disk and is never copied: a service
                # that holds data (or whose usage is unknown) stays where it is.
                why = service_storage.move_refusal_for(service)
                if why is not None:
                    raise sandbox_runners.refusal(
                        "service_storage_data_present",
                        "runner_id",
                        f"The service cannot move to another runner: {why}.",
                    )
                old_volume, old_volume_runner = service.storage_volume_exists, old_effective
                # Nothing is known of the new runner until its next listing.
                service.storage_volume_exists = False
                service.storage_used_bytes = None
                service.storage_locked = False
                service.storage_measured_at = None
                service.storage_volume_runner_id = None
            runner_audit = {
                "from": await sandbox_runners.runner_label(db, old_effective),
                "to": await sandbox_runners.runner_label(db, new_effective),
                "follows_default": sent["runner_id"] is None,
            }
            service.runner_id = sent["runner_id"]
            moved = old_effective != new_effective
            moved_to = new_effective
        if "display_name" in changes:
            new_display_name = changes["display_name"].strip()
            if new_display_name.lower() != server.display_name.lower():
                await check_display_name_free(db, new_display_name, exclude_id=service_id)
            server.display_name = new_display_name
            # Flush now so a race-lost rename is a 409 here, not an uncaught
            # IntegrityError from a later autoflushing statement.
            try:
                await db.flush()
            except IntegrityError as e:
                await db.rollback()
                raise_on_display_name_conflict(e)
        if "enabled" in changes:
            server.enabled = changes["enabled"]
        if cpus_sent:
            service.cpus = sent["cpus"]
        if daemons_sent:
            # The draft's: a container keeps up its revision's, so this changes nothing live
            # until a revision of it is published.
            service.daemons = daemons_json(body.daemons)
        stream_before = service.stream
        if stream_sent:
            # The draft's, like the daemons: a revision of it carries the new definition.
            service.stream = stream_json(body.stream)

        # Employee tokens: gone when OAuth is switched off, or its settings changed.
        # Stored tokens (an OAuth token, or an employee's own API key, which lives
        # in the same table) never survive a change of auth type, either way.
        if new_auth_type != server.auth_type or (
            plan is not None
            and snapshot is not None
            and was_oauth
            and tokens_invalidated_by(snapshot, plan)
        ):
            await db.execute(delete(OauthToken).where(OauthToken.mcp_server_id == service_id))
        server.auth_type = new_auth_type
        server.credential_scope = new_scope
        for field in ("credential_scheme", "credential_header"):
            if field in changes:
                setattr(server, field, changes[field])
        if plan is not None:
            apply_plan(server, plan)
            await write_plan_secret(db, service_id, plan)

        for field in (
            "source",
            "base_image",
            "packages",
            "pip_packages",
            "npm_packages",
            "files",
            "helper_files",
            "settings",
            "allow_install_scripts",
            "call_timeout_seconds",
            "max_concurrent_calls",
            "memory_mib",
            "call_nproc",
            "storage_enabled",
            "storage_size_mb",
            "idle_timeout_seconds",
            "max_lifetime_seconds",
            "lifecycle",
            "session_idle_seconds",
            "session_max_lifetime_seconds",
            "max_warm_sessions",
            "stream_max_fps",
            "stream_max_frame_bytes",
            "stream_daemon_safe",
        ):
            if field in changes:
                setattr(service, field, changes[field])
        if new_access != service.network_access:
            changes["network_access"] = new_access
        if "network_allowlist" in changes or "network_access" in changes:
            service.network_allowlist = allowlist
        service.network_access = new_access
        server.updated_at = now
        service.updated_at = now

        build_id = None
        revision_id = None
        revision_number = None
        source_hash_after, image_after = service_revisions.current_hashes(service)
        if image_after != image_before or moved:
            build_id = (await queue_build(db, service, actor.id)).id
            if moved:
                await environment_builds.supersede_queued_elsewhere(db, service_id, moved_to)
                # The published version's image too, when it is not the current one: employees
                # call it, and it must be on the new runner before their next call.
                await service_revisions.queue_published_image(db, service)
        if (source_hash_after, image_after) != hashes_before:
            queued = await queue_revision(db, service, actor.id)
            revision_id, revision_number = queued.id, queued.number
        if provenance is not None:
            await record_import(
                db,
                provenance,
                server_id=service_id,
                service_revision_id=revision_id,
                actor_id=actor.id,
            )
        try:
            await db.commit()
        except IntegrityError as e:
            await db.rollback()
            raise_on_display_name_conflict(e)
        await db.refresh(server)
        await db.refresh(service)
        # A draft edit never touches the values: employees call the published version, whose
        # declaration is unchanged. They are reconciled when a version is published.

        payload: dict[str, Any] = {
            "service_id": str(service_id),
            **_audit_fields(changes),
            **({"previous_helper_files": helper_files_before} if "helper_files" in changes else {}),
            **({"cpus": sent["cpus"]} if cpus_sent else {}),
            **(
                {
                    "daemons": daemons_json(body.daemons),
                    "previous_daemons": daemons_before,
                }
                if daemons_sent and daemons_json(body.daemons) != daemons_before
                else {}
            ),
            **(
                {"stream": stream_json(body.stream), "previous_stream": stream_before}
                if stream_sent and stream_json(body.stream) != stream_before
                else {}
            ),
        }
        if build_id is not None:
            payload["build_id"] = str(build_id)
        if revision_id is not None:
            payload["revision_id"] = str(revision_id)
            payload["revision_number"] = revision_number
        if "source_hash" in payload or source_hash_after != hashes_before[0]:
            # The revision's hash (code and daemons, see ``_audit_fields``) after the save, and
            # before it when it moved - whether the code or the daemons changed.
            payload["source_hash"] = source_hash_after
        if source_hash_after != hashes_before[0]:
            payload["previous_source_hash"] = hashes_before[0]
        if source_before != service.source:
            # What changed in the code, as a bounded diff (the audit row never holds the whole
            # source).
            diff = service_versions.bounded_diff(
                source_before, service.source, old_label="before", new_label="after"
            )
            if diff is not None:
                # A secret pasted into the code never reaches the audit row.
                payload["source_diff"] = service_secrets.redact_secrets(
                    diff.text, await service_secrets.load_values(service_id)
                )
                payload["source_diff_truncated"] = diff.truncated
        tables = list(_TABLES)
        if build_id is not None:
            tables.append("environment_builds")
        if revision_id is not None:
            tables.append("service_revisions")
        if changes or cpus_sent or daemons_sent or stream_sent or runner_audit is None:
            write_admin_action(
                admin_user_id=actor.id,
                action_type=AdminActionType.SERVICE_UPDATED,
                status=AdminActionStatus.CONFIRMED,
                confirmed_payload=payload,
                tables_written=tables,
            )
        for event, details in service_storage.storage_events(
            was_enabled=storage_before[0],
            was_size_mb=storage_before[1],
            enabled=service.storage_enabled,
            size_mb=service.storage_size_mb,
        ):
            write_admin_action(
                admin_user_id=actor.id,
                action_type=AdminActionType.SERVICE_STORAGE_CHANGED,
                status=AdminActionStatus.CONFIRMED,
                confirmed_payload={
                    "service_id": str(service_id),
                    "display_name": server.display_name,
                    "event": event,
                    **details,
                },
                tables_written=["services"],
            )
        if runner_audit is not None:
            write_admin_action(
                admin_user_id=actor.id,
                action_type=AdminActionType.SERVICE_RUNNER_CHANGED,
                status=AdminActionStatus.CONFIRMED,
                confirmed_payload={
                    "service_id": str(service_id),
                    "display_name": server.display_name,
                    **runner_audit,
                    **({"build_id": str(build_id)} if build_id is not None else {}),
                },
                tables_written=tables,
            )
        response = await _full_response(db, server, service)
    if moved:
        # After the commit and outside the session: its warm containers on the OLD runner end
        # (best effort, then that runner's sweeps; their kept processes go with the sandbox) -
        # those on the runner it runs on now, which a racing call started, stay.
        ended = await service_containers.end_containers_elsewhere_than(
            service_id, ServiceContainerEndReason.ADMIN_STOPPED, moved_to
        )
        await service_containers.remove_sandboxes(ended)
        if old_volume:
            # An empty folder was left on the old runner (a folder with data refuses the move).
            await service_containers.remove_service_data(service_id, [old_volume_runner])
    if set(changes) - {"display_name"}:
        # The kept-open processes of a per-user service were started under the old settings
        # (the allowlist, the auth, the lifecycle, the memory ...): they end now. The new
        # settings reach the next call through its key either way; this frees what the old
        # ones hold.
        await service_sessions.end_sessions(service_id)
    return response


@dataclass(frozen=True)
class DeletePreview:
    """What deleting a service takes with it, for the confirm card (names and
    counts only - never a secret's value)."""

    display_name: str
    versions: int
    secret_names: list[str]
    personas: list[str]
    live_containers: int


async def delete_preview(service_id: UUID) -> DeletePreview:
    """``NotFoundError`` (404) when there is no such service."""
    async with session() as db:
        server, _service = await _load_or_404(db, service_id)
        versions = (
            await db.execute(
                select(func.count())
                .select_from(ServiceRevision)
                .where(ServiceRevision.service_id == service_id)
            )
        ).scalar_one()
        secret_names = list(
            (
                await db.execute(
                    select(ServiceSecret.name)
                    .where(ServiceSecret.service_id == service_id)
                    .order_by(ServiceSecret.name)
                )
            )
            .scalars()
            .all()
        )
        personas = list(
            (
                await db.execute(
                    select(Persona.name)
                    .join(PersonaServer, PersonaServer.persona_id == Persona.id)
                    .where(PersonaServer.mcp_server_id == service_id)
                    .order_by(Persona.name)
                )
            )
            .scalars()
            .all()
        )
        live = len(await service_containers.live_for_service(db, service_id))
        return DeletePreview(server.display_name, versions, secret_names, personas, live)


async def delete_service(actor: Actor, service_id: UUID) -> None:
    """Delete the service (its ``mcp_servers`` row; the sidecar, revisions,
    builds, persona attachments and profile entries cascade) and write the audit
    row, then - the delete committed, the session closed - ask the runner to
    remove its images (best effort, ``remove_server_images``). Raises
    ``NotFoundError`` (404), or ``ConflictError`` (409) while a non-personal
    skill declares one of its tools."""
    async with session() as db:
        server, _service = await _load_or_404(db, service_id)
        skills_result = await db.execute(
            select(Skill)
            .join(SkillTool, SkillTool.skill_id == Skill.id)
            .where(SkillTool.mcp_server_id == service_id)
            .distinct()
        )
        await cascade_or_raise_on_personal_skills_for_server(
            db,
            service_id,
            list(skills_result.scalars().all()),
            message_fn=lambda non_personal: (
                f"{len(non_personal)} skill(s) use this service "
                f"({', '.join(repr(s.name) for s in non_personal)}); reassign or delete them first"
            ),
        )
        display_name = server.display_name
        # Read before the delete cascades the rows away.
        live_containers = await service_containers.live_for_service(db, service_id)
        # The runners holding its images, read before the builds cascade away.
        image_runners = await environment_builds.image_runner_ids(db, service_id)
        await db.delete(server)
        # The proof, in the same transaction, that THIS database deleted it (the data volume's
        # orphan reconcile asks for it).
        db.add(DeletedService(service_id=service_id))
        await db.commit()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SERVICE_DELETED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"service_id": str(service_id), "display_name": display_name},
            tables_written=[*_TABLES, "service_revisions", "environment_builds"],
        )
    # After the commit and outside the session: no transaction is held while the
    # runner works, and its answer can never undo the delete.
    await service_containers.remove_sandboxes(live_containers)
    # Its data folder (every runner that holds an image of it, or that a container was on):
    # only after the sandboxes are gone, since Docker refuses a volume still mounted.
    await service_containers.remove_service_data(
        service_id, [*image_runners, *(c.runner_id for c in live_containers)]
    )
    await remove_server_images(service_id, label="service", runner_ids=image_runners)


async def delete_stored_data(actor: Actor, service_id: UUID) -> ServiceStorageDeleteResponse:
    """Delete the service's stored data (its data folder on the runner): its warm containers are
    ended and their sandboxes removed first (Docker refuses a folder a sandbox still mounts),
    its kept-open processes end, then the runner removes the folder. The next call starts with an
    empty one (storage on) or none (off). Audited as ``service_storage_deleted`` with the size
    last measured. ``NotFoundError`` (404); ``ConflictError`` (409) when the runner cannot be
    reached or still has a sandbox mounting the folder (nothing is lost then: try again)."""
    async with session() as db:
        server, service = await _load_or_404(db, service_id)
        runner_id = await sandbox_runners.effective_runner_id(db, service.runner_id)
        display_name = server.display_name
        measured = service.storage_used_bytes
    ended = await service_containers.end_service_containers(
        service_id, ServiceContainerEndReason.ADMIN_STOPPED
    )
    await service_containers.remove_sandboxes(ended)
    await service_sessions.end_sessions(service_id)
    try:
        client = await sandbox_runners.client_for_recorded(runner_id, allow_disabled=True)
        result = await client.remove_service_data(service_id)
    except SandboxRunnerRequestError as exc:
        if exc.status_code == 409:
            raise ConflictError(
                "The data folder is still in use by a running sandbox; try again in a moment."
            ) from exc
        raise ConflictError(str(exc)) from exc
    except SandboxRunnerError as exc:
        raise ConflictError(f"The stored data could not be deleted: {exc}") from exc
    await service_storage.store_deleted(service_id)
    # The data is gone: there is nothing left for a pending `forget_user` to remove.
    async with session() as db:
        await service_forget.drop_for_service(db, service_id)
        await db.commit()
    write_admin_action(
        admin_user_id=actor.id,
        action_type=AdminActionType.SERVICE_STORAGE_DELETED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={
            "service_id": str(service_id),
            "display_name": display_name,
            "deleted": result.removed,
            "used_bytes": measured,
        },
        tables_written=["services"],
    )
    return ServiceStorageDeleteResponse(
        service_id=service_id, deleted=result.removed, deleted_bytes=measured
    )


async def request_service_build(actor: Actor, service_id: UUID) -> ServiceBuildResponse:
    """An admin's explicit image build of the service's current definition
    (audited as ``service_build_requested``; the build already queued or
    running for the hash when there is one). ``NotFoundError`` (404)."""
    return _build_response(await environment_builds.request_service_build(actor, service_id))


async def list_builds(service_id: UUID) -> list[ServiceBuildSummary]:
    """The service's image builds, newest first, without logs.
    ``NotFoundError`` (404)."""
    return [_build_summary(b) for b in await environment_builds.list_service_builds(service_id)]


async def get_build(service_id: UUID, build_id: UUID) -> ServiceBuildResponse:
    """One build of this service with its bounded log tail and error.
    ``NotFoundError`` (404)."""
    return _build_response(await environment_builds.get_service_build(service_id, build_id))


async def request_revision(actor: Actor, service_id: UUID) -> ServiceRevisionSummary:
    """Queue a fresh tool extraction of the service's current source and image
    (an admin retrying after a transient fault), or return the open one for
    that pair. Audited as ``service_revision_requested``. ``NotFoundError``
    (404)."""
    async with session() as db:
        _, service = await _load_or_404(db, service_id, lock=True)
        revision = await queue_revision(db, service, actor.id)
        revision_id = revision.id
        await db.commit()
        rows = [r for r in await service_revisions.list_revision_rows(db, service_id)]
        row = next(r for r in rows if r.id == revision_id)
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SERVICE_REVISION_REQUESTED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "service_id": str(service_id),
                "revision_id": str(revision_id),
                "source_hash": row.source_hash,
                "image_hash": row.image_hash,
            },
            tables_written=["service_revisions"],
        )
        return _revision_summary(row)


async def list_revisions(service_id: UUID) -> list[ServiceRevisionSummary]:
    """The service's revisions, newest first, without source or tools.
    ``NotFoundError`` (404)."""
    async with session() as db:
        if await db.get(Service, service_id) is None:
            raise NotFoundError(_NOT_FOUND)
        rows = await service_revisions.list_revision_rows(db, service_id)
        return await _with_publisher_names(db, [_revision_summary(row) for row in rows])


async def get_revision(service_id: UUID, revision_id: UUID) -> ServiceRevisionResponse:
    """One revision of this service with its frozen source, its extracted tools
    and a bounded diff of its source against the newest earlier version whose
    source differs (a re-extraction of the same code is not a new version of it).
    ``NotFoundError`` (404)."""
    async with session() as db:
        revision = await db.get(ServiceRevision, revision_id)
        service = await db.get(Service, service_id)
        if revision is None or revision.service_id != service_id or service is None:
            raise NotFoundError(_REVISION_NOT_FOUND)
        previous = (
            await db.execute(
                select(ServiceRevision.number, ServiceRevision.source)
                .where(
                    ServiceRevision.service_id == service_id,
                    ServiceRevision.number < revision.number,
                    ServiceRevision.source_hash != revision.source_hash,
                )
                .order_by(ServiceRevision.number.desc())
                .limit(1)
            )
        ).first()
        diff = (
            service_versions.bounded_diff(
                previous.source,
                revision.source,
                old_label=f"v{previous.number}",
                new_label=f"v{revision.number}",
            )
            if previous is not None
            else None
        )
        (summary,) = await _with_publisher_names(db, [_revision_summary(revision)])
        live_views = (
            {n: v.live_view for n, v in (await service_tool_settings.load(db, service_id)).items()}
            if service.runtime != ServiceRuntime.STDIO_MCP
            else None
        )
        return ServiceRevisionResponse(
            **summary.model_dump(),
            source=revision.source,
            tools=(
                _tool_responses(revision.tools, stream=revision.stream, live_views=live_views)
                if isinstance(revision.tools, list)
                else None
            ),
            settings=parse_declaration(revision.settings),
            daemons=[ServiceDaemonDefinition.model_validate(d) for d in revision.daemons or []]
            or None,
            stream=(
                ServiceStreamDefinition.model_validate(revision.stream) if revision.stream else None
            ),
            previous_number=previous.number if previous is not None else None,
            diff_from_previous=diff.text if diff is not None else None,
            diff_truncated=diff.truncated if diff is not None else False,
            published=service.published_revision_id == revision.id,
        )


def _tool_names(stored: Any) -> list[str]:
    return sorted(t.name for t in _tool_responses(stored))


async def publish_revision(actor: Actor, service_id: UUID, revision_id: UUID) -> ServiceResponse:
    """Make *revision_id* the version employees call.

    The ONE way the published pointer moves: a first publish, a new version and a
    rollback (publishing an older version) are the same act. Only a succeeded
    version can be published (422 ``revision_not_succeeded``); the version that
    is already published is a 409. Every new call from here on runs it; a call
    already running finishes on the version it started with, and the old
    version's container idles out.

    Audited as ``service_published`` with the version, its hashes and tool names,
    the version it replaces, whether this is a rollback, the tools added and
    removed, and a bounded diff of the source against the version replaced.
    ``NotFoundError`` (404), ``ValidationError`` (422), ``ConflictError`` (409)."""
    async with session() as db:
        server, service = await _load_or_404(db, service_id, lock=True)
        revision = await db.get(ServiceRevision, revision_id)
        if revision is None or revision.service_id != service_id:
            raise NotFoundError(_REVISION_NOT_FOUND)
        if server.auth_type == McpAuthType.OAUTH and not server.oauth_client_id:
            raise _refusal(
                ServiceDefinitionError(
                    "oauth_client_id_required", "oauth_client_id", OAUTH_CLIENT_MISSING_MESSAGE
                )
            )
        if revision.status != ServiceRevisionStatus.SUCCEEDED:
            raise _refusal(
                ServiceDefinitionError(
                    "revision_not_succeeded",
                    "revision_id",
                    f"Version {revision.number} has not succeeded ({revision.status}"
                    + (f": {revision.error}" if revision.error else "")
                    + "): only a version whose tools were extracted can be published.",
                )
            )
        previous = (
            await db.get(ServiceRevision, service.published_revision_id)
            if service.published_revision_id is not None
            else None
        )
        if previous is not None and previous.id == revision.id:
            raise ConflictError(f"Version {revision.number} is already published.")
        # A version that streams over daemons needs the statement, whichever way it becomes the
        # published one (a first publish, a new version or a rollback).
        try:
            await service_tool_settings.check_live_view_rule(
                db, service, published=revision, stream=service.stream, daemons=service.daemons
            )
        except ServiceDefinitionError as exc:
            raise _refusal(exc) from exc
        service.published_revision_id = revision.id
        service.published_at = datetime.now(UTC)
        service.published_by = actor.id
        service.updated_at = service.published_at
        revision.published_at = service.published_at
        revision.published_by = actor.id
        revision.published_automatically = False
        await db.commit()
        await db.refresh(server)
        await db.refresh(service)
        # Values are kept by name; one that no longer fits the declaration of the version now
        # called (a publish, or a rollback) falls back to its default: its row deleted, audited,
        # flagged once on the card.
        await definition_settings.reconcile(actor, service_id)

        before = _tool_names(previous.tools) if previous is not None else []
        after = _tool_names(revision.tools)
        payload: dict[str, Any] = {
            "service_id": str(service_id),
            "revision_id": str(revision.id),
            "revision_number": revision.number,
            "source_hash": revision.source_hash,
            "image_hash": revision.image_hash,
            "tools": after,
            "tools_added": sorted(set(after) - set(before)),
            "tools_removed": sorted(set(before) - set(after)),
            "first_publish": previous is None,
            "rollback": previous is not None and revision.number < previous.number,
        }
        if previous is not None:
            payload["previous_revision_id"] = str(previous.id)
            payload["previous_revision_number"] = previous.number
            payload["previous_source_hash"] = previous.source_hash
            diff = service_versions.bounded_diff(
                previous.source,
                revision.source,
                old_label=f"v{previous.number}",
                new_label=f"v{revision.number}",
            )
            if diff is not None:
                payload["source_diff"] = service_secrets.redact_secrets(
                    diff.text, await service_secrets.load_values(service_id)
                )
                payload["source_diff_truncated"] = diff.truncated
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SERVICE_PUBLISHED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload=payload,
            tables_written=["services"],
        )
        response = await _full_response(db, server, service)
    # Employees now call the new version: the kept-open processes of the old one are dead
    # weight (their keys name the old revision), so they end now instead of idling out.
    await service_sessions.end_sessions(service_id)
    return response


async def stop_container(actor: Actor, container_id: UUID) -> ServiceContainerStopResponse:
    """Stop a service's live warm container from the running-sandboxes list
    (``admin_stopped``): its row ends and the sandbox is deleted, so a call in
    flight is lost; the next call starts a fresh one. Audited as
    ``service_container_stopped``. ``NotFoundError`` (404) for an unknown id;
    ``stopped: false`` when it had already ended."""
    row = await service_containers.get_container(container_id)
    if row is None:
        raise NotFoundError("Service container not found")
    ended = await service_containers.end_container(
        container_id, ServiceContainerEndReason.ADMIN_STOPPED
    )
    if ended is not None:
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SERVICE_CONTAINER_STOPPED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "service_id": str(row.service_id),
                "container_id": str(container_id),
                "revision_id": str(row.revision_id) if row.revision_id else None,
            },
            tables_written=["service_containers"],
        )
        await service_containers.remove_sandboxes(
            [
                service_containers.LiveContainer(
                    container_id=ended.id, service_id=ended.service_id, sandbox_id=ended.sandbox_id
                )
            ]
        )
    return ServiceContainerStopResponse(
        id=container_id, service_id=row.service_id, stopped=ended is not None
    )


_LINE_RE = re.compile(r"\(line (\d+)\)")


def error_line_of(error: str | None) -> int | None:
    """The source line an extraction error names (``(line N)``), or None."""
    matches = _LINE_RE.findall(error or "")
    # The last: a message may quote an earlier "(line N)" of its own text.
    return int(matches[-1]) if matches else None


async def get_service_status(service_id: UUID) -> ServiceStatusResponse:
    """Where the service stands (image, latest build with its log tail, the
    draft's extraction and the line its error names, what is published, missing
    secrets, live containers). ``NotFoundError`` (404)."""
    current = await get_service(service_id)
    latest_build = None
    if current.latest_build is not None:
        latest_build = await get_build(service_id, current.latest_build.id)
    # The newest version's error is the one to fix, even when an older draft
    # still serves (``using_previous_revision``).
    latest = current.latest_revision
    error = latest.error if latest is not None and latest.status == "failed" else None
    return ServiceStatusResponse(
        service_id=current.id,
        display_name=current.display_name,
        enabled=current.enabled,
        image_status=current.image_status,
        image_hash=current.image_hash,
        latest_build=latest_build,
        draft_revision=current.draft_revision,
        latest_revision=latest,
        published_revision=current.published_revision,
        has_unpublished_changes=current.has_unpublished_changes,
        extraction_error=error,
        extraction_error_line=error_line_of(error),
        missing_secrets=current.missing_secrets,
        containers=await list_live_containers(service_id),
        sessions=await list_service_sessions(service_id),
    )


async def list_service_sessions(service_id: UUID) -> list[ServiceSessionSummary]:
    """The kept-open processes of a ``per_user`` service, newest use first: the employee, the
    version, the times. ``NotFoundError`` (404) for an unknown id; empty with no runner."""
    async with session() as db:
        await _load_or_404(db, service_id)
    views = await service_sessions.list_sessions(service_id)
    if not views:
        return []
    user_ids = {v.user_id for v in views if v.user_id is not None}
    revision_ids = {v.revision_id for v in views if v.revision_id is not None}
    async with session() as db:
        users = (
            {
                u.id: u
                for u in (await db.execute(select(User).where(User.id.in_(user_ids))))
                .scalars()
                .all()
            }
            if user_ids
            else {}
        )
        numbers: dict[UUID, int] = {}
        if revision_ids:
            numbers = dict(
                (
                    await db.execute(
                        select(ServiceRevision.id, ServiceRevision.number).where(
                            ServiceRevision.id.in_(revision_ids)
                        )
                    )
                ).all()
            )
    return [
        ServiceSessionSummary(
            id=v.key,
            container_id=v.container_id,
            user=(
                ServiceSessionUser(
                    id=v.user_id,
                    display_name=users[v.user_id].display_name,
                    email=users[v.user_id].email,
                )
                if v.user_id in users
                else None
            ),
            revision_id=v.revision_id,
            revision_number=numbers.get(v.revision_id) if v.revision_id is not None else None,
            started_at=v.started_at,
            last_used_at=v.last_used_at,
            busy=v.busy,
            requests=v.requests,
        )
        for v in views
    ]


async def end_service_session(actor: Actor, service_id: UUID, session_id: str) -> bool:
    """An admin ends one kept-open process (audited ``service_session_ended``). A running
    request finishes first. False when it had already ended. ``NotFoundError`` (404)."""
    async with session() as db:
        await _load_or_404(db, service_id)
    return await service_sessions.end_one(actor, service_id, session_id)


async def get_service_daemons(service_id: UUID) -> ServiceDaemonsResponse:
    """The published version's daemons with their live state, what CollHive gave up on, and the
    draft's when they differ (``service_daemon_status``). ``NotFoundError`` (404)."""
    found = await service_daemon_status.daemons_status(service_id)
    if found is None:
        raise NotFoundError(_NOT_FOUND)
    return found


async def restart_service_daemons(actor: Actor, service_id: UUID) -> ServiceDaemonsRestartResponse:
    """An admin restarts the daemons: what was given up on is forgotten and the live containers
    end, so the next call starts a fresh one (audited ``service_daemons_restarted``).
    ``NotFoundError`` (404)."""
    ended = await service_daemon_status.restart_daemons(actor, service_id)
    return ServiceDaemonsRestartResponse(service_id=service_id, containers_ended=ended)


async def list_live_containers(service_id: UUID | None = None) -> list[ServiceContainerSummary]:
    """The live warm containers (``starting`` or ``running``), newest first -
    one service's when *service_id* is given. No employee, no call."""
    return [
        ServiceContainerSummary(
            id=item.row.id,
            service=ServiceContainerService(
                id=item.row.service_id, display_name=item.service_display_name
            ),
            revision_id=item.row.revision_id,
            image_hash=item.row.image_hash,
            source_hash=item.row.source_hash,
            status=item.row.status,  # type: ignore[arg-type]  # live: starting | running
            published_revision=item.published_revision,
            revision_number=item.revision_number,
            started_at=item.row.started_at,
            last_used_at=item.row.last_used_at,
            idle_timeout_seconds=item.idle_timeout_seconds,
            max_lifetime_seconds=item.max_lifetime_seconds,
            idle_expires_at=item.row.last_used_at + timedelta(seconds=item.idle_timeout_seconds),
            lifetime_expires_at=item.row.started_at + timedelta(seconds=item.max_lifetime_seconds),
        )
        for item in await service_containers.list_live_containers(service_id)
    ]
