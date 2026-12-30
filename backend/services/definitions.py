"""Importing and exporting definitions.

A **definition** is an importable workspace (execution environment) or service,
described by ``definition.yaml`` and, for a service, its entry file
(``backend/schemas/definitions.py`` is the format, ``backend/definitions/package.py``
reads and writes the file). This module is the one owner of the three operations:

- **preview** parses the file and runs the *very validators a create runs*
  (``validate_create`` of the environment and service layers), writing nothing, and
  reports what the definition is and needs. A definition that would fail to import
  fails here, with the same ``{code, field, message}`` and ``field`` a path into the
  definition (``tools[0].argv_template``).
- **import** creates the record through the existing create services, so every
  existing rule applies: an environment *disabled*; a service *disabled and
  unpublished* with its build and first version queued as a normal create does. The
  record and its provenance row (``definition_imports``) are written in one
  transaction. A taken display name is a ``ConflictError`` (409). A definition
  never carries an OAuth client: an OAuth service is created with its endpoints and
  the admin enters the client id and secret afterwards.
- **export** writes the zip of an existing record's *live* settings - never a
  secret value, an OAuth client, an API key or ``enabled``.

The audit row of an import, ``definition_imported``, carries the kind, server id,
definition id and version and the files' hashes - never the source text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select

from backend.constants import (
    DEFAULT_DEFINITION_EXPORT_VERSION,
    DEFAULT_SERVICE_CALL_NPROC,
    DEFINITION_ID_MAX_LENGTH,
    SERVICE_DAEMONS_MIN_CONTEXT_API,
    SERVICE_FILES_MIN_CONTEXT_API,
    SERVICE_HELPERS_MIN_CONTEXT_API,
    SERVICE_SECRET_MIN_CONTEXT_API,
    SERVICE_SETTINGS_MIN_CONTEXT_API,
    SERVICE_SOURCE_FILE_NODE,
    SERVICE_SOURCE_FILE_PYTHON,
    SERVICE_SOURCE_FILE_STDIO_MCP,
    SERVICE_STORAGE_MIN_CONTEXT_API,
    SERVICE_STREAM_MIN_CONTEXT_API,
    SERVICE_STREAMING_FLAG_MIN_CONTEXT_API,
    WORKSPACE_DAEMONS_MIN_DEFINITION_SCHEMA,
    WORKSPACE_HELPERS_MIN_DEFINITION_SCHEMA,
    WORKSPACE_LIVE_VIEW_MIN_DEFINITION_SCHEMA,
    WORKSPACE_SECRET_MIN_DEFINITION_SCHEMA,
    WORKSPACE_SETTINGS_MIN_DEFINITION_SCHEMA,
    WORKSPACE_SITE_ALLOWLIST_MIN_DEFINITION_SCHEMA,
)
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    ServiceNetworkAccess,
    ServiceRevisionStatus,
    ServiceRuntime,
)
from backend.db.models.services import ServiceRevision
from backend.definitions.errors import DefinitionError, DefinitionRefusalCode
from backend.definitions.fetch import audit_url
from backend.definitions.package import (
    ParsedDefinition,
    build_definition_zip,
    parse_definition_upload,
)
from backend.environments import helper_files as helper_rules
from backend.environments.definition_settings import parse_declaration
from backend.environments.manifest import declared_secret_inputs
from backend.environments.service_validation import resolve_network_access
from backend.environments.stdio_mcp_spec import LaunchSpecError, image_packages, parse_launch_spec
from backend.schemas.definition_provenance import DefinitionFileInfo
from backend.schemas.definitions import (
    DEFINITION_ID_PATTERN,
    DEFINITION_VERSION_PATTERN,
    DefinitionHelper,
    DefinitionImportResponse,
    DefinitionNeeds,
    DefinitionPreviewResponse,
    DefinitionRefusal,
    DefinitionRequires,
    DefinitionSettingNeed,
    DefinitionTool,
    ServiceDefinition,
    ServiceStorageDefinition,
    WorkspaceDefinition,
    WorkspaceStreamDefinition,
)
from backend.schemas.execution_environments import (
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentResponse,
)
from backend.schemas.helper_files import HelperFileBody
from backend.schemas.service_stream import (
    ServiceStreamBlock,
    stream_tool_names,
    streaming_tools,
)
from backend.schemas.tool_services import ServiceCreate, ServiceResponse
from backend.services import definition_helper_files, service_secrets, service_tool_settings
from backend.services import execution_environments as environments
from backend.services import tool_services as services
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.definition_imports import ImportOrigin, ImportRecord
from backend.services.errors import NotFoundError, ValidationError
from backend.services.service_forget import HOOK_FORGET_USER
from backend.telemetry.writer import write_admin_action

_DEFINITION_ID_RE = re.compile(DEFINITION_ID_PATTERN)
_VERSION_RE = re.compile(DEFINITION_VERSION_PATTERN)
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_TABLES = ["mcp_servers", "definition_imports"]

#: The create validators name the entry file's text ``source``; a definition names it ``entry``.
_FIELD_RENAMES = {"source": "entry"}


def definition_refusal(error: DefinitionError) -> ValidationError:
    return ValidationError(
        error.message,
        detail=DefinitionRefusal(
            code=error.code, field=error.field, message=error.message
        ).model_dump(),
    )


def _refuse(code: DefinitionRefusalCode, field: str | None, message: str) -> ValidationError:
    return definition_refusal(DefinitionError(code, field, message))


def _in_definition_terms(exc: ValidationError) -> ValidationError:
    """A create validator's refusal with its ``field`` named as the definition names it."""
    detail = exc.detail
    field = detail.get("field") if isinstance(detail, dict) else None
    if isinstance(field, str):
        # `source` is the whole entry file; `source.package` a part of a launch spec.
        head, dot, rest = field.partition(".")
        if head in _FIELD_RENAMES:
            return ValidationError(
                str(exc),
                status_code=exc.status_code,
                detail={**detail, "field": _FIELD_RENAMES[head] + dot + rest},
            )
    return exc


def parse_upload(data: bytes) -> ParsedDefinition:
    try:
        return parse_definition_upload(data)
    except DefinitionError as exc:
        raise definition_refusal(exc) from exc


# --- definition -> create body ---------------------------------------------------------------


def helper_bodies(
    definition: WorkspaceDefinition | ServiceDefinition, contents: dict[str, str] | None
) -> list[HelperFileBody]:
    """The helper files a create takes: each listed file with the text read from the definition."""
    return [
        HelperFileBody(path=h.path, content=(contents or {})[h.path], executable=h.executable)
        for h in definition.helpers
    ]


def listed_helpers(
    helpers: list[dict[str, Any]],
) -> tuple[list[DefinitionHelper], dict[str, str]]:
    """The ``helpers`` list of a definition for stored helper files, sorted by path, and the
    text of each by path (what the archive carries as ``helpers/<path>``)."""
    ordered = sorted(helpers, key=lambda h: h["path"])
    return (
        [
            DefinitionHelper(
                path=h["path"],
                sha256=helper_rules.sha256_of(h["content"]),
                size=len(h["content"].encode("utf-8")),
                executable=bool(h.get("executable", False)),
            )
            for h in ordered
        ],
        {h["path"]: h["content"] for h in ordered},
    )


def environment_create_body(
    definition: WorkspaceDefinition,
    display_name: str,
    runner_id: UUID | None = None,
    helper_contents: dict[str, str] | None = None,
) -> ExecutionEnvironmentCreate:
    """The body an environment create takes for *definition*: disabled, named *display_name*, on
    *runner_id* (None: follow the default runner). *helper_contents*: the text of the helper
    files the definition lists, by path."""
    return ExecutionEnvironmentCreate(
        display_name=display_name,
        enabled=False,
        runner_id=runner_id,
        cpus=definition.cpus,
        memory_mib=definition.memory_mib,
        work_mib=definition.work_mib,
        gpu=definition.gpu,
        base_image=definition.base_image,
        packages=definition.packages,
        python_enabled=definition.python_enabled,
        node_enabled=definition.node_enabled,
        pip_packages=definition.pip_packages,
        npm_packages=definition.npm_packages,
        allow_install_scripts=definition.allow_install_scripts,
        files=list(definition.files),
        helper_files=helper_bodies(definition, helper_contents),
        daemons=list(definition.daemons or []),
        settings=list(definition.settings or []) or None,
        internet_access=definition.internet_access,
        # The definition's suggested sites: an import sets them, the admin may change them.
        network_allowlist=definition.network_allowlist,
        exec_tool_enabled=definition.exec_tool_enabled,
        idle_timeout_seconds=definition.idle_timeout_seconds,
        max_lifetime_seconds=definition.max_lifetime_seconds,
        max_instances=definition.max_instances,
        helper_max_count=definition.helper_max_count,
        helper_max_bytes=definition.helper_max_bytes,
        # Only what the definition states (the create's own limits otherwise).
        **(
            {
                "stream_max_fps": definition.stream.max_fps,
                "stream_max_frame_bytes": definition.stream.max_frame_bytes,
            }
            if definition.stream is not None
            else {}
        ),
        tools=list(definition.tools),
    )


def _storage_fields(definition: ServiceDefinition) -> dict[str, Any]:
    """The data-folder fields a create takes: only what the definition states (the create's own
    defaults, no folder, otherwise)."""
    if definition.storage is None:
        return {}
    return {
        "storage_enabled": definition.storage.enabled,
        "storage_size_mb": definition.storage.size_mb,
    }


def _daemon_fields(definition: ServiceDefinition) -> dict[str, Any]:
    """The daemons a create takes: only what the definition states (none otherwise)."""
    if definition.daemons is None:
        return {}
    return {"daemons": definition.daemons}


def _stream_fields(definition: ServiceDefinition) -> dict[str, Any]:
    """The live view a create takes: only what the definition states (none otherwise)."""
    if definition.stream is None:
        return {}
    return {
        "stream": definition.stream.version_part(),
        "stream_max_fps": definition.stream.max_fps,
        "stream_max_frame_bytes": definition.stream.max_frame_bytes,
        "stream_daemon_safe": definition.stream.daemon_safe,
    }


def service_create_body(
    definition: ServiceDefinition,
    source: str,
    display_name: str,
    runner_id: UUID | None = None,
    helper_contents: dict[str, str] | None = None,
) -> ServiceCreate:
    """The body a service create takes for *definition* and its entry file: disabled,
    named *display_name*, without an OAuth client, on *runner_id* (None: follow the default
    runner). *helper_contents*: the text of the helper files the definition lists, by path."""
    # The lifecycle settings a definition does not state are the create's own defaults.
    stated = {
        field: value
        for field in ("session_idle_seconds", "session_max_lifetime_seconds")
        if (value := getattr(definition, field)) is not None
    }
    return ServiceCreate(
        display_name=display_name,
        runtime=definition.runtime,
        enabled=False,
        runner_id=runner_id,
        cpus=definition.cpus,
        source=source,
        base_image=definition.base_image,
        packages=definition.packages,
        pip_packages=definition.pip_packages,
        npm_packages=definition.npm_packages,
        files=list(definition.files),
        helper_files=helper_bodies(definition, helper_contents),
        allow_install_scripts=definition.allow_install_scripts,
        network_allowlist=definition.network_allowlist,
        network_access=definition.network_access,
        call_timeout_seconds=definition.call_timeout_seconds,
        max_concurrent_calls=definition.max_concurrent_calls,
        memory_mib=definition.memory_mib,
        call_nproc=definition.call_nproc or DEFAULT_SERVICE_CALL_NPROC,
        **_storage_fields(definition),
        **_daemon_fields(definition),
        **({"settings": definition.settings} if definition.settings else {}),
        **_stream_fields(definition),
        idle_timeout_seconds=definition.idle_timeout_seconds,
        max_lifetime_seconds=definition.max_lifetime_seconds,
        lifecycle=definition.lifecycle,
        max_warm_sessions=definition.max_warm_sessions,
        **stated,
        auth_type=definition.auth_type,  # type: ignore[arg-type]
        credential_scope=definition.credential_scope,
        credential_scheme=definition.credential_scheme,
        credential_header=definition.credential_header,
        oauth_authorize_url=definition.oauth_authorize_url,
        oauth_token_url=definition.oauth_token_url,
        oauth_scopes=definition.oauth_scopes,
    )


def _setting_needs(settings: list[Any] | None) -> list[DefinitionSettingNeed]:
    """The settings a definition declares, as its preview and import result list them."""
    return [
        DefinitionSettingNeed(
            name=s.name, label=s.label, type=s.type, required=bool(getattr(s, "required", False))
        )
        for s in settings or []
    ]


def _needs(
    definition: WorkspaceDefinition | ServiceDefinition, source: str | None = None
) -> DefinitionNeeds:
    if isinstance(definition, ServiceDefinition):
        pip_packages, npm_packages = definition.pip_packages, definition.npm_packages
        if definition.runtime == ServiceRuntime.STDIO_MCP:
            # The one package its launch spec names (the preview shows what is installed).
            try:
                pip_packages, npm_packages = image_packages(parse_launch_spec(source or ""))
            except LaunchSpecError:
                pass
        return DefinitionNeeds(
            pip_packages=pip_packages,
            npm_packages=npm_packages,
            packages=definition.packages,
            allow_install_scripts=definition.allow_install_scripts,
            files=list(definition.files),
            helpers=list(definition.helpers),
            network_allowlist=definition.network_allowlist,
            network_access=resolve_network_access(
                definition.network_access, definition.network_allowlist
            ),
            call_nproc=definition.call_nproc or DEFAULT_SERVICE_CALL_NPROC,
            storage_enabled=bool(definition.storage and definition.storage.enabled),
            storage_size_mb=definition.storage.size_mb if definition.storage else None,
            daemons=[d.name for d in definition.daemons or []],
            live_view_tools=list(definition.stream.tools) if definition.stream else [],
            cpus=definition.cpus,
            memory_mib=definition.memory_mib,
            auth_type=definition.auth_type,
            credential_scope=definition.credential_scope,
            secrets=definition.secrets,
            settings=_setting_needs(definition.settings),
            tools_read_from_code=True,
        )
    return DefinitionNeeds(
        pip_packages=definition.pip_packages,
        npm_packages=definition.npm_packages,
        packages=definition.packages,
        allow_install_scripts=definition.allow_install_scripts,
        files=list(definition.files),
        helpers=list(definition.helpers),
        daemons=[d.name for d in definition.daemons or []],
        settings=_setting_needs(definition.settings),
        internet_access=definition.internet_access,
        network_allowlist=list(definition.network_allowlist or []),
        cpus=definition.cpus,
        memory_mib=definition.memory_mib,
        work_mib=definition.work_mib,
        gpu=definition.gpu,
        live_view_tools=[tool.name for tool in definition.tools if tool.live_view],
        tools=[tool.name for tool in definition.tools],
    )


# --- preview and import ----------------------------------------------------------------------


def _validated(parsed: ParsedDefinition, display_name: str) -> None:
    """The create validators of the definition's kind, on *display_name*."""
    definition = parsed.definition
    try:
        if isinstance(definition, ServiceDefinition):
            services.validate_create(
                service_create_body(
                    definition, parsed.source or "", display_name, None, parsed.helper_contents
                ),
                defer_oauth_client=True,
                declared_secrets=len(definition.secrets),
            )
        else:
            environments.validate_create(
                environment_create_body(definition, display_name, None, parsed.helper_contents)
            )
    except ValidationError as exc:
        raise _in_definition_terms(exc) from exc


async def preview_definition(data: bytes) -> DefinitionPreviewResponse:
    """What a definition file is and needs. Writes nothing. Raises ``ValidationError``
    (422) when the file or the definition is refused - the refusals an import would
    give. A definition this CollHive cannot run (a newer ``context`` API) is returned
    with ``compatible=false`` and the reason."""
    parsed = parse_upload(data)
    definition = parsed.definition
    if parsed.incompatible is None:
        _validated(parsed, definition.name)
    return DefinitionPreviewResponse(
        kind=definition.kind,
        id=definition.id,
        name=definition.name,
        description=definition.description,
        version=definition.version,
        requires=definition.requires,
        compatible=parsed.incompatible is None,
        incompatible=(
            DefinitionRefusal(
                code=parsed.incompatible.code,
                field=parsed.incompatible.field,
                message=parsed.incompatible.message,
            )
            if parsed.incompatible is not None
            else None
        ),
        files=parsed.files,
        source=parsed.source,
        entry=definition.entry if isinstance(definition, ServiceDefinition) else None,
        needs=_needs(definition, parsed.source),
    )


async def import_definition(
    actor: Actor,
    data: bytes,
    display_name: str | None = None,
    *,
    origin: ImportOrigin | None = None,
    runner_id: UUID | None = None,
) -> DefinitionImportResponse:
    """Create the record a definition describes, disabled (a service also unpublished).

    The display name is *display_name* when given, else the definition's. Raises
    ``ValidationError`` (422) for a refused file or definition, ``ConflictError``
    (409) when the display name is taken by any tool source. *origin* is the
    catalogue source the files were downloaded from, recorded as provenance. *runner_id*
    is the runner the record is created on (None: the default runner); a
    size the definition asks for that exceeds that runner's maximum is refused, naming the
    numbers, so the admin can pick a bigger runner."""
    parsed = parse_upload(data)
    if parsed.incompatible is not None:
        raise definition_refusal(parsed.incompatible)
    definition = parsed.definition
    name = (display_name or "").strip() or definition.name
    record = ImportRecord(
        kind=definition.kind,
        definition_id=definition.id,
        definition_version=definition.version,
        files=parsed.files,
        source=origin.source_url if origin else None,
        source_id=origin.source_id if origin else None,
    )
    try:
        if isinstance(definition, ServiceDefinition):
            created: ServiceResponse | ExecutionEnvironmentResponse = await services.create_service(
                actor,
                service_create_body(
                    definition, parsed.source or "", name, runner_id, parsed.helper_contents
                ),
                provenance=record,
                defer_oauth_client=True,
                declared_secrets=len(definition.secrets),
            )
        else:
            created = await environments.create_execution_environment(
                actor,
                environment_create_body(definition, name, runner_id, parsed.helper_contents),
                provenance=record,
            )
    except ValidationError as exc:
        raise _in_definition_terms(exc) from exc
    write_admin_action(
        admin_user_id=actor.id,
        action_type=AdminActionType.DEFINITION_IMPORTED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={
            "kind": definition.kind,
            "server_id": str(created.id),
            "display_name": created.display_name,
            "definition_id": definition.id,
            "definition_version": definition.version,
            "files": [f.model_dump() for f in parsed.files],
            **(
                {"source_id": str(origin.source_id), "source": audit_url(origin.source_url)}
                if origin
                else {}
            ),
        },
        tables_written=_TABLES,
    )
    return DefinitionImportResponse(kind=definition.kind, server_id=created.id)


# --- export ----------------------------------------------------------------------------------


@dataclass
class ExportedDefinition:
    filename: str
    content: bytes
    definition_id: str
    version: str
    files: list[DefinitionFileInfo]


def slug_of(display_name: str, fallback: str) -> str:
    """A definition id generated from a display name: lower-case letters, digits and
    hyphens. Generated on the fly, never stored."""
    slug = _SLUG_RE.sub("-", display_name.lower()).strip("-")[:DEFINITION_ID_MAX_LENGTH]
    slug = slug.strip("-")
    return slug if slug and _DEFINITION_ID_RE.fullmatch(slug) else fallback


def _export_identity(
    display_name: str,
    fallback: str,
    definition_id: str | None,
    version: str | None,
    imported_version: str | None,
) -> tuple[str, str]:
    chosen_id = (definition_id or "").strip() or slug_of(display_name, fallback)
    if not _DEFINITION_ID_RE.fullmatch(chosen_id):
        raise _refuse(
            "definition_id_invalid",
            "definition_id",
            "The definition id is lower-case letters, digits and hyphens, starting with a "
            "letter or digit, at most 63 characters.",
        )
    chosen_version = (
        (version or "").strip() or imported_version or DEFAULT_DEFINITION_EXPORT_VERSION
    )
    if not _VERSION_RE.fullmatch(chosen_version) or len(chosen_version) > 64:
        raise _refuse("version_invalid", "version", "The version is a semantic version like 1.2.0.")
    return chosen_id, chosen_version


def _packaged(
    definition: WorkspaceDefinition | ServiceDefinition,
    source: str | None,
    helper_contents: dict[str, str] | None = None,
) -> ExportedDefinition:
    content, files = build_definition_zip(definition, source, helper_contents)
    return ExportedDefinition(
        filename=f"{definition.id}-{definition.version}.zip",
        content=content,
        definition_id=definition.id,
        version=definition.version,
        files=files,
    )


async def export_environment(
    environment_id: UUID, *, definition_id: str | None = None, version: str | None = None
) -> ExportedDefinition:
    """The zip of an execution environment's live settings. ``NotFoundError`` (404);
    ``ValidationError`` (422) for a malformed *definition_id* or *version*."""
    environment = await environments.get_execution_environment(environment_id)
    chosen_id, chosen_version = _export_identity(
        environment.display_name,
        "workspace",
        definition_id,
        version,
        environment.imported_from.definition_version if environment.imported_from else None,
    )
    live_view = any(t.live_view for t in environment.tools)
    helpers, helper_contents = listed_helpers(
        await definition_helper_files.environment_helper_files(environment_id)
    )
    try:
        definition = WorkspaceDefinition(
            kind="workspace",
            id=chosen_id,
            name=environment.display_name,
            description="",
            version=chosen_version,
            # An export with a tool that has a live view needs the newer format, so an older
            # CollHive refuses it instead of dropping the setting.
            # An export declares exactly what it needs: daemons need the newest format, helper
            # files the one before it, a live view the one before that, else 1.
            requires=DefinitionRequires(
                definition_schema=(
                    WORKSPACE_SETTINGS_MIN_DEFINITION_SCHEMA
                    if environment.settings
                    else WORKSPACE_SECRET_MIN_DEFINITION_SCHEMA
                    if any(declared_secret_inputs(t.input_schema) for t in environment.tools)
                    else WORKSPACE_SITE_ALLOWLIST_MIN_DEFINITION_SCHEMA
                    if environment.network_allowlist
                    else WORKSPACE_DAEMONS_MIN_DEFINITION_SCHEMA
                    if environment.daemons
                    else WORKSPACE_HELPERS_MIN_DEFINITION_SCHEMA
                    if helpers
                    else WORKSPACE_LIVE_VIEW_MIN_DEFINITION_SCHEMA
                    if live_view
                    else 1
                )
            ),
            base_image=environment.base_image,
            packages=environment.packages,
            python_enabled=environment.python_enabled,
            node_enabled=environment.node_enabled,
            pip_packages=environment.pip_packages,
            npm_packages=environment.npm_packages,
            allow_install_scripts=environment.allow_install_scripts,
            files=list(environment.files),
            helpers=helpers,
            daemons=list(environment.daemons) or None,
            settings=list(environment.settings) or None,
            internet_access=environment.internet_access,
            network_allowlist=environment.network_allowlist,
            exec_tool_enabled=environment.exec_tool_enabled,
            idle_timeout_seconds=environment.idle_timeout_seconds,
            max_lifetime_seconds=environment.max_lifetime_seconds,
            max_instances=environment.max_instances,
            helper_max_count=environment.helper_max_count,
            helper_max_bytes=environment.helper_max_bytes,
            # Only what the record states: a record on the runner's default
            # exports no size, so the file still imports into an older CollHive.
            cpus=environment.cpus,
            memory_mib=environment.memory_mib,
            work_mib=environment.work_mib,
            gpu=environment.gpu,
            stream=(
                WorkspaceStreamDefinition(
                    max_fps=environment.stream_max_fps,
                    max_frame_bytes=environment.stream_max_frame_bytes,
                )
                if live_view
                else None
            ),
            tools=[
                DefinitionTool(
                    name=t.name,
                    description=t.description,
                    input_schema=t.input_schema,
                    argv_template=t.argv_template,
                    timeout_seconds=t.timeout_seconds,
                    read_only=t.read_only,
                    destructive=t.destructive,
                    live_view=t.live_view,
                )
                for t in environment.tools
            ],
        )
    except PydanticValidationError as exc:
        raise _export_invalid(exc) from exc
    return _packaged(definition, None, helper_contents)


_HOOK_NAME_RE = re.compile(r"\b(?:forget_user|forgetUser)\b")


def _scan_hooks(source: str) -> list[str]:
    """The hooks an unbuilt draft appears to use, by the shims' public names."""
    return [HOOK_FORGET_USER] if _HOOK_NAME_RE.search(source) else []


_STREAMING_FLAG_RE = re.compile(r"\.streaming\b")
_SECRET_INPUT_RE = re.compile(r"\bSecret\b|\bsecret\(")


def _declares_secret_input(source: str, runtime: str) -> bool:
    """Whether the code appears to declare a secret input (the shims' ``Secret`` / ``secret()``,
    context API 7). An older CollHive cannot run it, so the export must declare 7; over-declaring
    is harmless. A stdio MCP service has no shim."""
    return runtime != ServiceRuntime.STDIO_MCP and bool(_SECRET_INPUT_RE.search(source))


def _reads_streaming_flag(source: str, runtime: str) -> bool:
    """Whether the code appears to read ``context.streaming`` (context API 5). The shims of an
    older CollHive lack it, so the export must declare 5; over-declaring is harmless. A stdio MCP
    service has no ``context``."""
    return runtime != ServiceRuntime.STDIO_MCP and bool(_STREAMING_FLAG_RE.search(source))


async def _export_source(
    service: ServiceResponse, revision_id: UUID | None
) -> tuple[
    str,
    list[str],
    list[Any] | None,
    list[Any],
    dict[str, Any] | None,
    list[str] | None,
    list[dict[str, Any]],
]:
    """The code to export (the chosen version's, else the published version's, else the draft),
    the hooks that version declares, its daemons, its build-time files, its live view
    definition and its helper files (a version's are frozen on it, like its code; the draft's are
    the service's own).

    A draft's hooks are stored too (``finish_revision`` records them on every succeeded build),
    so with nothing published and no *revision_id* they come from the newest succeeded revision
    whose source hash equals the draft's (both are ``service_revisions.source_hash`` of the
    source). With no such build (never built, or edited since) they
    cannot be known from storage, so the draft source is scanned for the shims' public hook
    names (Python ``forget_user``, Node ``forgetUser``): a hit counts as the hook, which at
    worst declares ``context_api`` 2 for a service that does not register it."""
    draft_files = [f.model_dump() for f in service.files]
    draft_helpers = await definition_helper_files.service_helper_files(service.id)
    draft_stream = service.stream.model_dump(mode="json") if service.stream else None
    # None: the draft's tools are not known yet (never built), so nothing can be said against it.
    draft_tools = [t.name for t in service.tools] or None
    async with session() as db:
        wanted = revision_id
        if wanted is None and service.published_revision is not None:
            wanted = service.published_revision.id
        if wanted is None:
            built = (
                await db.execute(
                    select(ServiceRevision)
                    .where(
                        ServiceRevision.service_id == service.id,
                        ServiceRevision.status == ServiceRevisionStatus.SUCCEEDED,
                        ServiceRevision.source_hash == service.source_hash,
                    )
                    .order_by(ServiceRevision.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if built is not None:
                return (
                    service.source,
                    list(built.hooks or []),
                    service.daemons or None,
                    draft_files,
                    draft_stream,
                    [t["name"] for t in built.tools or [] if isinstance(t, dict)],
                    draft_helpers,
                )
            if service.runtime == ServiceRuntime.STDIO_MCP:
                # A launch spec cannot register hooks (see ``forget_user_hook``): no scan.
                return (
                    service.source,
                    [],
                    service.daemons or None,
                    draft_files,
                    draft_stream,
                    None,
                    [],
                )
            return (
                service.source,
                _scan_hooks(service.source),
                service.daemons or None,
                draft_files,
                draft_stream,
                draft_tools,
                draft_helpers,
            )
        revision = (
            await db.execute(
                select(ServiceRevision).where(
                    ServiceRevision.id == wanted, ServiceRevision.service_id == service.id
                )
            )
        ).scalar_one_or_none()
        if revision is None:
            raise NotFoundError("Revision not found")
        return (
            revision.source,
            list(revision.hooks or []),
            revision.daemons or None,
            list(revision.files or []),
            revision.stream or None,
            [t["name"] for t in revision.tools or [] if isinstance(t, dict)],
            [dict(h) for h in revision.helper_files or []],
        )


async def export_service(
    service_id: UUID,
    *,
    definition_id: str | None = None,
    version: str | None = None,
    revision_id: UUID | None = None,
) -> ExportedDefinition:
    """The zip of a service: the code of *revision_id*, else of the published version,
    else of the draft, with the service's current settings. ``secrets`` lists the
    names the service stores or its code reads, never a value. ``NotFoundError`` (404);
    ``ValidationError`` (422) for a malformed *definition_id* or *version*."""
    service = await services.get_service(service_id)
    source, hooks, daemons, files, stream, tool_names, stored_helpers = await _export_source(
        service, revision_id
    )
    helpers, helper_contents = listed_helpers(stored_helpers)
    # The admin's per-tool switches over the exported version's definition: the effective
    # settings are what is written.
    switches = {
        s.tool_name: s.live_view for s in await service_tool_settings.list_settings(service_id)
    }
    streaming = (
        []
        if service.runtime == ServiceRuntime.STDIO_MCP
        else _effective_stream_tools(stream, switches, tool_names)
    )
    chosen_id, chosen_version = _export_identity(
        service.display_name,
        "service",
        definition_id,
        version,
        service.imported_from.definition_version if service.imported_from else None,
    )
    overview = await service_secrets.list_secrets(service_id)
    # The names the service stores, plus those the EXPORTED code reads (which may be another
    # version's than the draft the service's own missing list is computed from).
    names = sorted(
        {s.name for s in overview.secrets}
        | set(service_secrets.referenced_names(source, service.runtime))
    )
    return _packaged(
        _service_definition(
            service,
            chosen_id,
            chosen_version,
            names,
            hooks,
            daemons,
            files,
            stream,
            streaming,
            _reads_streaming_flag(source, service.runtime),
            helpers,
            _declares_secret_input(source, service.runtime),
            await _export_settings(service, revision_id),
        ),
        source,
        helper_contents,
    )


async def _export_settings(service: ServiceResponse, revision_id: UUID | None) -> list[Any]:
    """The settings declaration to export: the chosen version's, else the published version's,
    else the draft's."""
    wanted = revision_id or (service.published_revision.id if service.published_revision else None)
    if wanted is None:
        return list(service.settings)
    async with session() as db:
        raw = (
            await db.execute(
                select(ServiceRevision.settings).where(
                    ServiceRevision.id == wanted, ServiceRevision.service_id == service.id
                )
            )
        ).scalar_one_or_none()
    return parse_declaration(raw)


def _effective_stream_tools(
    stream: dict[str, Any] | None,
    switches: dict[str, bool | None],
    tool_names: list[str] | None = None,
) -> list[str]:
    """The tools that stream, definition order first: the version's ``stream.tools`` with the
    admin's switches applied (off removes, on adds). A switch is kept by tool name across
    versions, so only the tools the exported version HAS count (*tool_names*; None = not known,
    a draft never built): the export says "a tool of this version streams" or says nothing."""
    named = stream_tool_names(stream)
    streaming = streaming_tools(named, switches)
    if tool_names is not None:
        streaming &= set(tool_names)
    return [t for t in named if t in streaming] + sorted(streaming - set(named))


def _service_definition(
    service: ServiceResponse,
    chosen_id: str,
    chosen_version: str,
    names: list[str],
    hooks: list[str],
    daemons: list[Any] | None,
    files: list[Any],
    stream: dict[str, Any] | None,
    streaming: list[str],
    reads_streaming_flag: bool = False,
    helpers: list[DefinitionHelper] | None = None,
    takes_secret: bool = False,
    settings: list[Any] | None = None,
) -> ServiceDefinition:
    try:
        return _build_service_definition(
            service,
            chosen_id,
            chosen_version,
            names,
            hooks,
            daemons,
            files,
            stream,
            streaming,
            reads_streaming_flag,
            helpers,
            takes_secret,
            settings,
        )
    except PydanticValidationError as exc:
        raise _export_invalid(exc) from exc


def _export_invalid(exc: PydanticValidationError) -> ValidationError:
    error = exc.errors(include_input=False, include_url=False, include_context=False)[0]
    loc = tuple(error["loc"])
    field = ".".join(str(p) for p in loc) or None
    return _refuse(
        "export_invalid",
        field,
        f"This record cannot be written as a definition ({field or 'the definition'}: "
        f"{str(error['msg'])[:200]}).",
    )


def _build_service_definition(
    service: ServiceResponse,
    chosen_id: str,
    chosen_version: str,
    names: list[str],
    hooks: list[str],
    daemons: list[Any] | None,
    files: list[Any],
    stream: dict[str, Any] | None,
    streaming: list[str],
    reads_streaming_flag: bool = False,
    helpers: list[DefinitionHelper] | None = None,
    takes_secret: bool = False,
    settings: list[Any] | None = None,
) -> ServiceDefinition:
    return ServiceDefinition(
        kind="service",
        id=chosen_id,
        name=service.display_name,
        description="",
        version=chosen_version,
        requires=DefinitionRequires(
            definition_schema=1,
            # What the definition uses decides it: daemons and build-time files need v3; a data
            # folder or a
            # `forget_user` hook (the exported version's stored hooks) needs v2; anything else
            # stays readable by an older CollHive.
            context_api=(
                SERVICE_SETTINGS_MIN_CONTEXT_API
                if settings
                else SERVICE_SECRET_MIN_CONTEXT_API
                if takes_secret
                else SERVICE_HELPERS_MIN_CONTEXT_API
                if helpers
                else SERVICE_STREAMING_FLAG_MIN_CONTEXT_API
                if reads_streaming_flag
                else SERVICE_STREAM_MIN_CONTEXT_API
                if streaming
                else SERVICE_DAEMONS_MIN_CONTEXT_API
                if daemons
                else SERVICE_FILES_MIN_CONTEXT_API
                if files
                else SERVICE_STORAGE_MIN_CONTEXT_API
                if service.storage_enabled or HOOK_FORGET_USER in hooks
                else 1
            ),
        ),
        runtime=service.runtime,
        entry={
            ServiceRuntime.NODE: SERVICE_SOURCE_FILE_NODE,
            ServiceRuntime.STDIO_MCP: SERVICE_SOURCE_FILE_STDIO_MCP,
        }.get(service.runtime, SERVICE_SOURCE_FILE_PYTHON),
        base_image=service.base_image,
        packages=service.packages,
        # A stdio MCP service names its package in the launch spec, not in the lists.
        pip_packages=[] if service.runtime == ServiceRuntime.STDIO_MCP else service.pip_packages,
        npm_packages=[] if service.runtime == ServiceRuntime.STDIO_MCP else service.npm_packages,
        files=files,
        helpers=helpers or [],
        allow_install_scripts=service.allow_install_scripts,
        network_allowlist=service.network_allowlist,
        # Only when the allowlist does not already say it (in practice `public_web`): a none or
        # allowlist export needs nothing new, so it still imports into an older CollHive.
        network_access=(
            None
            if service.network_access == resolve_network_access(None, service.network_allowlist)
            else service.network_access  # type: ignore[arg-type]
        ),
        auth_type=service.auth_type or "none",  # type: ignore[arg-type]
        credential_scope=service.credential_scope,  # type: ignore[arg-type]
        credential_scheme=service.credential_scheme,  # type: ignore[arg-type]
        credential_header=service.credential_header,
        oauth_authorize_url=service.oauth_authorize_url,
        oauth_token_url=service.oauth_token_url,
        oauth_scopes=service.oauth_scopes,
        call_timeout_seconds=service.call_timeout_seconds,
        max_concurrent_calls=service.max_concurrent_calls,
        memory_mib=service.memory_mib,
        call_nproc=(
            None if service.call_nproc == DEFAULT_SERVICE_CALL_NPROC else service.call_nproc
        ),
        cpus=service.cpus,
        # Only a folder that is on, so an export of an ordinary service still imports into an
        # older CollHive.
        storage=(
            ServiceStorageDefinition(enabled=True, size_mb=service.storage_size_mb)
            if service.storage_enabled
            else None
        ),
        daemons=daemons or None,
        settings=settings or None,
        # The EFFECTIVE live view (the definition's tools with the admin's switches applied), and
        # only when a tool streams, so an ordinary export still imports into an older CollHive.
        stream=(
            ServiceStreamBlock(
                tools=streaming,
                kinds=(stream or {}).get("kinds") or ServiceStreamBlock().kinds,
                max_fps=service.stream_max_fps,
                max_frame_bytes=service.stream_max_frame_bytes,
                daemon_safe=service.stream_daemon_safe,
            )
            if streaming
            else None
        ),
        idle_timeout_seconds=service.idle_timeout_seconds,
        max_lifetime_seconds=service.max_lifetime_seconds,
        lifecycle=service.lifecycle,
        session_idle_seconds=service.session_idle_seconds,
        session_max_lifetime_seconds=service.session_max_lifetime_seconds,
        max_warm_sessions=service.max_warm_sessions,
        # A service open to the whole web has no secret (the credential guard): a name its
        # code happens to read is not declared, or the definition would refuse its own import.
        secrets=[] if service.network_access == ServiceNetworkAccess.PUBLIC_WEB else names,
    )
