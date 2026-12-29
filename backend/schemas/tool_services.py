"""Pydantic schemas for the admin services API.

Request bodies carry types only: every rule (bounds, package names, the network
allowlist, the auth combinations) is checked by the service
(``backend/services/tool_services.py`` via
``backend/environments/service_validation.py``), so the REST adapter refuses with
the structured ``ServiceRefusal`` (``{code, field, message}``, as environments do).

The auth fields mirror ``McpServerCreate``'s names (the credential shape and
OAuth settings). A service has no URL, so OAuth is never discovered:
``oauth_authorize_url``, ``oauth_token_url``, ``oauth_client_id`` and
``oauth_client_secret`` are all entered by hand. A shared credential is not
offered yet (service secrets are a later slice).

These schemas are serialised to OpenAPI / TypeScript by the codegen pipeline -
never hand-edit the generated output.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, SecretStr, computed_field, field_validator

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    DEFAULT_SERVICE_CALL_NPROC,
    DEFAULT_SERVICE_CALL_TIMEOUT_SECONDS,
    DEFAULT_SERVICE_IDLE_TIMEOUT_SECONDS,
    DEFAULT_SERVICE_MAX_CONCURRENT_CALLS,
    DEFAULT_SERVICE_MAX_LIFETIME_SECONDS,
    DEFAULT_SERVICE_MEMORY_MIB,
    DEFAULT_SERVICE_SESSION_IDLE_SECONDS,
    DEFAULT_SERVICE_SESSION_MAX_LIFETIME_SECONDS,
    DEFAULT_SERVICE_STORAGE_MB,
    DEFAULT_STREAM_MAX_FPS,
    DEFAULT_STREAM_MAX_FRAME_BYTES,
    STREAM_CALL_ID_PATTERN,
    service_max_concurrent_calls_allowed,
)
from backend.db.constants import DEFAULT_MCP_CREDENTIAL_HEADER, McpAuthType
from backend.environments.definition_settings import CheckedSettingsList, SettingDeclaration
from backend.environments.service_validation import ServiceRefusalCode
from backend.schemas._tool_source_create import RefusesNameField
from backend.schemas.definition_provenance import DefinitionProvenance, UpdateAvailable
from backend.schemas.execution_environments import (
    EnvironmentBuildStatusName,
    EnvironmentFile,
    ImageStatus,
    InstalledPackagesResponse,
)
from backend.schemas.helper_files import HelperFileBody, HelperFileSummary
from backend.schemas.mcp_servers import _validate_credential_header
from backend.schemas.sandbox_runners import SandboxRunnerRef
from backend.schemas.service_daemons import DaemonList, ServiceDaemonDefinition
from backend.schemas.service_stream import ServiceStreamDefinition

ServiceRuntimeName = Literal["python", "node", "stdio_mcp"]
# `per_conversation` is room in the design, not a value yet.
ServiceLifecycleName = Literal["per_call", "per_user"]
ServiceNetworkAccessName = Literal["none", "allowlist", "public_web"]
ServiceRevisionStatusName = Literal["queued", "running", "succeeded", "failed"]


class ServiceCreate(RefusesNameField):
    # display_name is the only name (unique across every tool
    # source); a stray ``name`` is a 422, not silently ignored.
    display_name: str
    # Fixed for the service's life: a PATCH carrying it is refused
    # (``runtime_immutable``).
    runtime: ServiceRuntimeName
    enabled: bool = True
    # The sandbox runner it runs on (its containers, its image). Null = follow the
    # default runner. A definition never names a runner; an import takes one as a separate
    # argument (default: the default runner).
    runner_id: UUID | None = None
    # The container's CPUs. Null = the runner's default; a value above the
    # runner's maximum is refused (422), never clamped. `memory_mib` stays the service's own
    # setting, now bounded by its runner's maximum too.
    cpus: int | None = None
    source: str = ""
    base_image: str = DEFAULT_ENVIRONMENT_BASE_IMAGE
    packages: list[str] = []
    pip_packages: list[str] = []
    npm_packages: list[str] = []
    files: list[EnvironmentFile] = Field(
        default=[],
        description=(
            "Pinned build-time files, as an execution environment's: each an https:// url "
            "pinned by sha256, placed or unpacked under /opt/ or /usr/local/share/ when the "
            "image is built (needs context API 3). Nothing from them runs at build time."
        ),
    )
    helper_files: list[HelperFileBody] = Field(
        default=[],
        description=(
            "Helper files: small text files written beside the entry file, versioned with the "
            "code (a Python service imports them, a Node service imports them with a relative "
            "path). Not for a stdio MCP service. Needs context API 6."
        ),
    )
    allow_install_scripts: bool = False
    network_allowlist: list[str] = Field(
        default=[],
        description=(
            "Where the service may connect: host, *.host, host:port or ip:port entries. "
            "Used with network_access 'allowlist' (at least one entry); empty with 'none' and "
            "'public_web'."
        ),
    )
    network_access: ServiceNetworkAccessName | None = Field(
        default=None,
        description=(
            "'none' (no network), 'allowlist' (only network_allowlist) or 'public_web' (any "
            "public website on ports 80 and 443; the service can have no auth and no secrets). "
            "Absent: 'allowlist' when network_allowlist has entries, else 'none'."
        ),
    )
    call_timeout_seconds: int = DEFAULT_SERVICE_CALL_TIMEOUT_SECONDS
    max_concurrent_calls: int = DEFAULT_SERVICE_MAX_CONCURRENT_CALLS
    # The container's memory (MiB); each concurrent call gets an equal share of it and a share
    # below the floor is refused.
    memory_mib: int = DEFAULT_SERVICE_MEMORY_MIB
    # The process and thread limit of each call: a headless browser needs about 130.
    call_nproc: int = DEFAULT_SERVICE_CALL_NPROC
    # The optional persistent data folder: on/off, and the size (MB) it may grow to.
    storage_enabled: bool = False
    storage_size_mb: int = DEFAULT_SERVICE_STORAGE_MB
    # Long-running processes kept up in the container (at most 4); None: none. Set by a
    # definition's import.
    daemons: DaemonList | None = None
    # Settings: values an admin sets in Studio that every call gets, read as
    # `context.settings["NAME"]` (a secret setting as `context.secrets["NAME"]`). Rides with the
    # version like the code (at most 32; rules: `backend/environments/definition_settings.py`).
    settings: CheckedSettingsList | None = None
    # The live view: the tools a definition says stream (rides with the version), the limits
    # they stream under, and the statement that no daemon produces what is streamed. Set by a
    # definition's import; an admin's per-tool switch overrides the tools.
    stream: ServiceStreamDefinition | None = None
    stream_max_fps: int = DEFAULT_STREAM_MAX_FPS
    stream_max_frame_bytes: int = DEFAULT_STREAM_MAX_FRAME_BYTES
    stream_daemon_safe: bool = False
    # The warm container's lease: unused this long it is removed; it never
    # lives past the maximum lifetime (idle <= lifetime).
    idle_timeout_seconds: int = DEFAULT_SERVICE_IDLE_TIMEOUT_SECONDS
    max_lifetime_seconds: int = DEFAULT_SERVICE_MAX_LIFETIME_SECONDS
    # The process lifecycle. None = the runtime's default: a stdio MCP
    # service keeps a process per employee (`per_user`), a code service starts one per call.
    # Only a stdio MCP service may be `per_user`. `max_warm_sessions` None = the default, or
    # as many as the memory can give each the call floor.
    lifecycle: ServiceLifecycleName | None = None
    session_idle_seconds: int = DEFAULT_SERVICE_SESSION_IDLE_SECONDS
    session_max_lifetime_seconds: int = DEFAULT_SERVICE_SESSION_MAX_LIFETIME_SECONDS
    max_warm_sessions: int | None = None
    # Auth, the names of McpServerCreate. None = no auth; static_api_key needs
    # credential_scope="per_user" (each employee's own credential); oauth needs
    # the three URLs/ID below and the client secret.
    auth_type: McpAuthType | None = None
    credential_scope: Literal["shared", "per_user"] = "per_user"
    credential_scheme: Literal["bearer", "basic", "header"] = "bearer"
    credential_header: str = DEFAULT_MCP_CREDENTIAL_HEADER
    oauth_authorize_url: str | None = None
    oauth_token_url: str | None = None
    oauth_scopes: list[str] | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None  # write-only

    @field_validator("credential_header")
    @classmethod
    def _check_credential_header(cls, v: str) -> str:
        return _validate_credential_header(v)


class ServicePatch(BaseModel):
    """Only the fields sent change. ``runtime`` is accepted only to be refused
    (422 ``runtime_immutable``) - it cannot change after create."""

    display_name: str | None = None
    enabled: bool | None = None
    # The one field where an explicit null is a value, not "unchanged": it means
    # "follow the default runner". Changing it ends the service's warm containers and kept
    # processes on the old runner and queues its build on the new one.
    runner_id: UUID | None = None
    # The container's CPUs. An explicit null clears it (the runner's default
    # applies); a value above the
    # runner's maximum is refused (422), never clamped. `memory_mib` stays the service's own
    # setting, now bounded by its runner's maximum too.
    cpus: int | None = None
    runtime: str | None = None
    source: str | None = None
    base_image: str | None = None
    packages: list[str] | None = None
    pip_packages: list[str] | None = None
    npm_packages: list[str] | None = None
    files: list[EnvironmentFile] | None = None
    # Replaces the whole list when sent ([] clears it); null is "unchanged".
    helper_files: list[HelperFileBody] | None = None
    allow_install_scripts: bool | None = None
    network_allowlist: list[str] | None = None
    network_access: ServiceNetworkAccessName | None = None
    call_timeout_seconds: int | None = None
    max_concurrent_calls: int | None = None
    memory_mib: int | None = None
    call_nproc: int | None = None
    storage_enabled: bool | None = None
    storage_size_mb: int | None = None
    # Unlike the other fields, an explicit null removes the daemons (unset leaves them).
    daemons: DaemonList | None = None
    # Replaces the whole declaration when sent ([] removes it); null is "unchanged". The admin's
    # values are kept by name.
    settings: CheckedSettingsList | None = None
    # Likewise an explicit null removes the live view's tools (the limits and the daemon
    # statement are plain fields: unset leaves them).
    stream: ServiceStreamDefinition | None = None
    stream_max_fps: int | None = None
    stream_max_frame_bytes: int | None = None
    stream_daemon_safe: bool | None = None
    idle_timeout_seconds: int | None = None
    max_lifetime_seconds: int | None = None
    lifecycle: ServiceLifecycleName | None = None
    session_idle_seconds: int | None = None
    session_max_lifetime_seconds: int | None = None
    max_warm_sessions: int | None = None
    auth_type: McpAuthType | None = None
    credential_scope: Literal["shared", "per_user"] | None = None
    credential_scheme: Literal["bearer", "basic", "header"] | None = None
    credential_header: str | None = None
    oauth_authorize_url: str | None = None
    oauth_token_url: str | None = None
    oauth_scopes: list[str] | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None  # write-only; empty = keep existing

    @field_validator("credential_header")
    @classmethod
    def _check_credential_header(cls, v: str | None) -> str | None:
        return None if v is None else _validate_credential_header(v)


class ServiceToolResponse(BaseModel):
    """One tool of a revision. For a stdio MCP service ``read_only`` /
    ``destructive`` are the EFFECTIVE flags (the admin's override, else the server's own
    annotation, which is ``server_read_only`` / ``server_destructive``), and ``enabled`` is
    the admin's live switch - a disabled tool is not offered to employees and cannot run."""

    name: str
    description: str = ""
    input_schema: dict[str, Any]
    read_only: bool = False
    destructive: bool = False
    enabled: bool = True
    # The admin's description for the model (``description`` above is then the override) and
    # the server's own.
    description_override: str | None = None
    server_description: str | None = None
    read_only_override: bool | None = None
    destructive_override: bool | None = None
    server_read_only: bool | None = None
    server_destructive: bool | None = None
    # The live view: whether this tool streams now (the admin's switch, else the definition's
    # `stream.tools`), what the admin's switch says (null = follow the definition) and whether
    # the version's definition names the tool.
    streams: bool = False
    live_view_override: bool | None = None
    streams_by_definition: bool = False

    @computed_field  # type: ignore[prop-decorator]
    @property
    def takes_secret(self) -> list[str]:
        """The inputs that take a secret the employee types (``x-collhive-secret``): the assistant
        never sees the value; empty for a tool that takes none."""
        from backend.environments.manifest import declared_secret_inputs

        return declared_secret_inputs(self.input_schema)


class ServiceToolSettingBody(BaseModel):
    """``PUT /services/{id}/tool-settings/{tool}``: the WHOLE setting of one tool - every field
    is required, so a partial body is refused instead of silently resetting what it left out
    (an omitted ``enabled`` would re-enable a disabled tool). ``null`` for an override or the
    description means "the server's own"."""

    enabled: bool
    read_only: bool | None
    destructive: bool | None
    description: str | None
    # A CODE service's only per-tool setting: true turns the tool's live view on, false turns it
    # off even where the definition names it, null follows the definition. A stdio MCP service
    # has no live view (it is refused there). Unlike the fields above it may be left out (null).
    live_view: bool | None = None


class ServiceToolSettingResponse(BaseModel):
    tool_name: str
    enabled: bool
    read_only: bool | None = None
    destructive: bool | None = None
    description: str | None = None
    live_view: bool | None = None
    updated_at: datetime
    updated_by: UUID | None = None


class ServiceRevisionSummary(BaseModel):
    """One revision (a saved change of the source or the image), without its
    frozen source or tools."""

    id: UUID
    service_id: UUID
    # The version number an admin reads ("v7"), 1, 2, 3... per service.
    number: int
    source_hash: str
    image_hash: str
    runtime: ServiceRuntimeName
    status: ServiceRevisionStatusName
    error: str | None = None
    requested_by: UUID | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    # When and by whom this version was last published; ``published_automatically``
    # means CollHive did it (an image-only rebuild), with no admin behind it.
    published_at: datetime | None = None
    published_by: UUID | None = None
    published_by_name: str | None = None
    published_automatically: bool = False


class ServiceRevisionResponse(ServiceRevisionSummary):
    """One revision with the source it froze and the tools extracted from it
    (null until it succeeded)."""

    source: str
    tools: list[ServiceToolResponse] | None = None
    # The daemons the version froze (None: none): what a container of it keeps up.
    daemons: list[ServiceDaemonDefinition] | None = None
    # The settings the version declares (what its calls read).
    settings: list[SettingDeclaration] = []
    # The live view the version froze (None: none): the tools its definition says stream.
    stream: ServiceStreamDefinition | None = None
    # A unified diff of the source against the newest earlier version with a
    # different source; null when there is none. Bounded: ``diff_truncated`` says it was cut.
    previous_number: int | None = None
    diff_from_previous: str | None = None
    diff_truncated: bool = False
    # Whether this is the version employees call now.
    published: bool = False


class ServiceBuildSummary(BaseModel):
    """One image build job of a service, without its log. The job table is the
    environments': ``environment_builds``."""

    id: UUID
    service_id: UUID
    image_hash: str
    # The runner the build ran (or runs) on; None for the implicit dev runner.
    runner_id: UUID | None = None
    status: EnvironmentBuildStatusName
    error: str | None = None
    requested_by: UUID | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None


class ServiceBuildResponse(ServiceBuildSummary):
    """One build with what it built and its bounded log tail."""

    base_image: str
    packages: list[str]
    pip_packages: list[str] = []
    npm_packages: list[str] = []
    allow_install_scripts: bool = False
    installed: InstalledPackagesResponse | None = None
    image: str = Field(description="The image tag: collhive-env/<service_id>:<image_hash>.")
    image_id: str | None = None
    log_tail: str | None = None
    image_removed_at: datetime | None = None


class ServiceSourceWarning(BaseModel):
    """A line of the code that looks like it holds a credential: the save went
    through, the admin is told (the message never contains the value)."""

    line: int
    kind: Literal["stored_secret", "credential_literal"]
    message: str


class ServiceLaunchConfigFile(BaseModel):
    """A stdio MCP service's config file, as its launch spec states it (templates only)."""

    template: str
    filename: str
    path_in_env: str | None = None
    arg_placeholder: bool = False


class ServiceLaunch(BaseModel):
    """A stdio MCP service's launch spec as data: the editor's form reads
    it, so the browser needs no YAML parser. ``env`` values and the config template hold
    PLACEHOLDERS (``{{ credential.value }}``), never values."""

    package: str
    command: list[str]
    env: dict[str, str] = {}
    config_file: ServiceLaunchConfigFile | None = None


class ServiceResponse(BaseModel):
    # The mcp_servers id - what a persona attaches and a profile names.
    id: UUID
    display_name: str
    enabled: bool
    # The service's own runner choice (null = follows the default) and the runner
    # that resolves to now (the default's, or the in-process dev runner's).
    runner_id: UUID | None = None
    runner: SandboxRunnerRef | None = None
    # The container's CPUs. Null = the runner's default; a value above the
    # runner's maximum is refused (422), never clamped. `memory_mib` stays the service's own
    # setting, now bounded by its runner's maximum too.
    cpus: int | None = None
    runtime: ServiceRuntimeName
    source: str
    # A stdio MCP service's launch spec, parsed (null for a code service or a source that
    # does not parse): what the editor's form shows.
    launch: ServiceLaunch | None = None
    source_hash: str
    base_image: str
    packages: list[str]
    pip_packages: list[str]
    npm_packages: list[str]
    files: list[EnvironmentFile]
    # The draft's helper files (paths, sizes, executable flags; the content is read file by file).
    helper_files: list[HelperFileSummary] = []
    allow_install_scripts: bool
    network_allowlist: list[str]
    network_access: ServiceNetworkAccessName
    call_timeout_seconds: int
    max_concurrent_calls: int
    # `memory_mib` is the container's memory. `max_concurrent_calls_allowed` is the
    # most a save may set with it (each call must get at least the memory floor); a service
    # above it (saved before the limit existed, with a count no memory can carry) runs with its
    # calls clamped to it and the page says so. `call_memory_mib` is what each of its calls may
    # use now, clamping included.
    memory_mib: int = DEFAULT_SERVICE_MEMORY_MIB
    max_concurrent_calls_allowed: int = Field(default_factory=service_max_concurrent_calls_allowed)
    call_memory_mib: int = 0
    call_nproc: int = DEFAULT_SERVICE_CALL_NPROC
    # The persistent data folder: on/off and its size limit (MB).
    storage_enabled: bool = False
    storage_size_mb: int = DEFAULT_SERVICE_STORAGE_MB
    # What the runner last reported of it (read-only; None until it has measured): the bytes it
    # holds, whether it is full (read-only for calls), and when the runner was last heard.
    # `storage_used_bytes` is null when there is no folder yet or it has not been measured.
    storage_used_bytes: int | None = None
    storage_locked: bool = False
    storage_measured_at: datetime | None = None
    # The daemons the service keeps up (None: none).
    daemons: list[ServiceDaemonDefinition] | None = None
    # The settings the DRAFT declares (the values are read from `.../settings`).
    settings: list[SettingDeclaration] = []
    # A required setting is not set yet: the tools cannot be used until an admin sets it.
    needs_setup: bool = False
    # The live view: the DRAFT's definition (tools, kinds), the limits and the daemon statement.
    # Per tool, ``tools[].streams`` says whether it streams now.
    stream: ServiceStreamDefinition | None = None
    stream_max_fps: int = DEFAULT_STREAM_MAX_FPS
    stream_max_frame_bytes: int = DEFAULT_STREAM_MAX_FRAME_BYTES
    stream_daemon_safe: bool = False
    # The draft or the published version has daemons: a tool may then stream only with
    # ``stream_daemon_safe`` (the page shows the statement; the server refuses without it).
    stream_needs_daemon_statement: bool = False
    # Whether the PUBLISHED version declares the `forget_user` hook (CollHive calls it when an
    # employee is deleted, so the service removes their data from its folder). False for a
    # service with no published version and for every stdio MCP service (no SDK there).
    forget_user_hook: bool = False
    # Deletions of removed employees' data that keep failing (3 or more attempts, retried for
    # ever) and the last error of the oldest of them; 0 and null when none is failing.
    pending_forget_jobs: int = 0
    forget_user_last_error: str | None = None
    # Deletions of removed employees' data that wait because the published version no longer
    # declares the hook (they run again once a version with it is published).
    forget_jobs_without_hook: int = 0
    idle_timeout_seconds: int
    max_lifetime_seconds: int
    # The process lifecycle: `per_call` (a fresh process for every call) or `per_user`
    # (one kept open per employee and credential). `lifecycle_options` is what this runtime
    # may be set to (a code service: only `per_call`). A kept process holds one call slot for
    # its whole life, so `max_warm_sessions` obeys the memory rule: `max_warm_sessions_allowed`
    # is the most a save may set with the container's memory.
    lifecycle: ServiceLifecycleName = "per_call"
    lifecycle_options: list[ServiceLifecycleName] = ["per_call"]
    session_idle_seconds: int = DEFAULT_SERVICE_SESSION_IDLE_SECONDS
    session_max_lifetime_seconds: int = DEFAULT_SERVICE_SESSION_MAX_LIFETIME_SECONDS
    max_warm_sessions: int = 5
    max_warm_sessions_allowed: int = Field(default_factory=service_max_concurrent_calls_allowed)
    # Auth (the McpServerResponse names). The client secret is never returned.
    auth_type: str | None = None
    credential_scope: str = "per_user"
    credential_scheme: str = "bearer"
    credential_header: str = DEFAULT_MCP_CREDENTIAL_HEADER
    oauth_authorize_url: str | None = None
    oauth_token_url: str | None = None
    oauth_scopes: list[str] | None = None
    oauth_client_id: str | None = None
    has_oauth_client_secret: bool = False
    # The DRAFT's tools (what the editor shows and Try it runs by default): the
    # newest succeeded revision of the current source and image, else
    # (using_previous_revision) the newest succeeded one of an earlier definition;
    # empty while there is none.
    tools: list[ServiceToolResponse]
    draft_revision: ServiceRevisionSummary | None = None
    using_previous_revision: bool = False
    latest_revision: ServiceRevisionSummary | None = None
    # What employees call: the published revision (null until an admin first
    # publishes one - the service then has no tools for employees) and the tool
    # names of it, which personas attach.
    published_revision: ServiceRevisionSummary | None = None
    published_at: datetime | None = None
    published_by: UUID | None = None
    manifest_tool_names: list[str]
    # The current source/image differ from the published revision's (or nothing
    # is published yet): a save is waiting for Publish.
    has_unpublished_changes: bool = True
    # Secret names the draft source reads that have no value yet.
    missing_secrets: list[str] = []
    # Whether the service has any stored secret (the credential guard, which the
    # Network tab reads to explain why "Any public website" is off).
    has_secrets: bool = False
    # Lines of the draft that look like a credential is written in them.
    source_warnings: list[ServiceSourceWarning] = []
    # The image: its hash for the current definition, status, latest build and
    # the versions the active build installed.
    image_hash: str
    image_status: ImageStatus
    latest_build: ServiceBuildSummary | None = None
    installed: InstalledPackagesResponse | None = None
    # Where it was imported from (a definition file), null for a record made by hand.
    imported_from: DefinitionProvenance | None = None
    # A newer version of the imported definition is in a source's cached catalogue.
    update_available: UpdateAvailable | None = None
    created_at: datetime
    updated_at: datetime


class ServiceContainerService(BaseModel):
    id: UUID
    display_name: str


class ServiceContainerSummary(BaseModel):
    """One live warm container of a service, for the admin's running-sandboxes
    list. It names no employee and no call: a container serves every
    employee's calls of one revision."""

    id: UUID
    service: ServiceContainerService
    revision_id: UUID | None = None
    image_hash: str
    source_hash: str
    status: Literal["starting", "running"]
    # Whether it runs the service's published revision (else an earlier one
    # idling out, or a draft being tried).
    published_revision: bool
    revision_number: int | None = None
    started_at: datetime
    last_used_at: datetime
    # The service's current lease, and when each would end the container
    # (``last_used_at`` + idle, ``started_at`` + lifetime). The runner's lease
    # stays the authority on liveness.
    idle_timeout_seconds: int
    max_lifetime_seconds: int
    idle_expires_at: datetime
    lifetime_expires_at: datetime


class ServiceSessionUser(BaseModel):
    id: UUID
    display_name: str
    email: str


class ServiceSessionSummary(BaseModel):
    """One kept-open process of a ``per_user`` service, for the admin's
    Status view: which employee it serves, which version it runs, when it started and was
    last used. Never a credential, a key's inputs or a call's arguments. ``id`` is an opaque
    handle (an HMAC, not derivable from the employee's credential) to end it with."""

    id: str
    container_id: UUID
    user: ServiceSessionUser | None = None
    revision_id: UUID | None = None
    revision_number: int | None = None
    started_at: datetime
    last_used_at: datetime
    # A request is running in it now (ending it then waits for that request).
    busy: bool
    requests: int


class ServiceSessionEndResponse(BaseModel):
    # False when no live container held a process with this handle any more.
    ended: bool


class ServiceSecretStatus(BaseModel):
    """What the API says of a secret: its name, that it is set and when - never
    the value."""

    name: str
    is_set: bool = True
    updated_at: datetime


class ServiceSecretsResponse(BaseModel):
    secrets: list[ServiceSecretStatus]
    # Names the draft source reads (a static scan of ``context.secrets["NAME"]``).
    referenced: list[str]
    # Referenced names with no value yet.
    missing: list[str]


class ServiceSecretSet(BaseModel):
    """The body of ``PUT /{id}/secrets/{name}``. Write-only: the value is stored
    encrypted and never returned."""

    value: SecretStr


class ServiceTryFile(BaseModel):
    """A file Try it sends to the tool for this one run: the tool
    parameter that takes it holds ``token`` (``<attachment:N>``), the tool reads
    the bytes with ``context.read_file(token)``. Never stored."""

    token: str
    name: str
    content_type: str | None = None
    data_base64: str


class ServiceTrySentFile(BaseModel):
    """A file the call sent (``context.send_file``): returned in the response so the
    admin can download it, never stored."""

    name: str
    size: int
    content_type: str
    data_base64: str


class ServiceTryRequest(BaseModel):
    """Run one tool of a version as the calling admin (Try it)."""

    tool: str
    arguments: dict[str, Any] = {}
    # The files the arguments' `<attachment:N>` tokens name, for this run only.
    files: list[ServiceTryFile] = []
    # Which version to run; null = the draft (the newest succeeded version of the
    # current definition). Any succeeded version can be tried.
    revision_id: UUID | None = None
    # The id of this run's live view, from ``POST /{id}/try/live`` (which also gave the access
    # handle): the run uses it as its call id when the tool streams, so the page can open the
    # view while the run is still going. Ignored when the tool does not stream.
    live_call_id: str | None = Field(default=None, pattern=STREAM_CALL_ID_PATTERN)


ServiceTryOutcome = Literal[
    "ok",
    "tool_error",
    "credential_rejected",
    "crash",
    "result_too_large",
    "timeout",
    "output_limit",
    "sandbox_destroyed",
    "start_failed",
    "busy",
    "refused",
    "files_refused",
    "failed",
    "not_runnable",
    "needs_credential",
    "needs_oauth",
]


class ServiceTryNeedsCredential(BaseModel):
    """The admin has not stored their own credential for this service: the same
    Connect form an employee gets (``PUT /api/me/tokens/{server_id}``)."""

    server_id: UUID
    server_name: str
    credential_scheme: str


class ServiceTryCrash(BaseModel):
    type: str
    message: str
    traceback: str


class ServiceTryLive(BaseModel):
    """Try it's live view, minted before the run: send ``call_id`` as ``live_call_id`` in the
    run's request and open the view with ``handle`` (``POST /api/live-view/stream``, the handle
    in the body). The view opens once the run has started, and ends with it; before that the
    stream answers 404, so retry briefly."""

    call_id: str
    handle: str
    expires_in_seconds: int


class ServiceTryResponse(BaseModel):
    """The result of Try it. Always 200: a failed call is an outcome, not an
    HTTP error. ``logs`` are the run's ``context.log`` lines (shown to the admin
    only; never stored)."""

    outcome: ServiceTryOutcome
    ok: bool
    result: Any | None = None
    # The message the model would see (or the refusal that stopped the call).
    error: str | None = None
    logs: list[str] = []
    logs_dropped: int = 0
    crash: ServiceTryCrash | None = None
    stderr_tail: str | None = None
    # The files the call sent, for download (from this response only).
    files: list[ServiceTrySentFile] = []
    duration_ms: int = 0
    revision_id: UUID | None = None
    revision_number: int | None = None
    source_hash: str | None = None
    needs_credential: ServiceTryNeedsCredential | None = None
    # The service uses OAuth and the admin has no (valid) token: start a consent
    # with ``POST /api/admin/tools/mcp-servers/{id}/connect-my-account``.
    needs_oauth: bool = False


class ServiceReadToolsResponse(BaseModel):
    """ "Read tools as me": the tools of a stdio MCP service's version read
    with the admin's OWN credential or OAuth token. It always answers: ``ok`` (the tools were
    stored as that version's), ``needs_credential`` / ``needs_oauth`` (the admin has not
    connected, as Try it), ``not_runnable`` (the version is still being extracted, or the
    runner is not configured) or ``failed`` (``error`` is the server's own message, scrubbed
    and clipped)."""

    outcome: Literal["ok", "needs_credential", "needs_oauth", "not_runnable", "failed"]
    error: str | None = None
    needs_credential: ServiceTryNeedsCredential | None = None
    revision_id: UUID | None = None
    revision_number: int | None = None
    tools: list[ServiceToolResponse] = []


DaemonLiveState = Literal[
    "starting", "ready", "restarting", "exhausted", "stopped", "not_running", "unknown"
]


class ServiceDaemonStatus(BaseModel):
    """One daemon of the published version: what it declares, how it runs now in the service's
    live container, and whether CollHive has given up on it."""

    definition: ServiceDaemonDefinition
    # `not_running`: no live container of the published version. `unknown`: there is one but its
    # runner could not be asked (see ``ServiceDaemonsResponse.live_error``).
    state: DaemonLiveState
    restart_count: int = 0
    last_exit_code: int | None = None
    # The end of the daemon's output, scrubbed of the service's secrets like a call's stderr tail.
    log_tail: str = ""
    # Given up on (it ran out of restarts again in the container CollHive replaced): calls run
    # without it until `failed_until`, a new published version or a restart.
    failed: bool = False
    failed_until: datetime | None = None


class ServiceDaemonsResponse(BaseModel):
    """``GET /{id}/daemons``: the daemons of the PUBLISHED version merged with their live state,
    and the draft's when they differ."""

    service_id: UUID
    # The published version the daemons belong to; None when nothing is published (then
    # ``daemons`` is empty and only ``draft_daemons`` may be set).
    revision_number: int | None = None
    daemons: list[ServiceDaemonStatus] = []
    # The draft's daemons when they differ from the published version's (or nothing is published
    # and the draft has some): they run once that version is published.
    draft_daemons: list[ServiceDaemonDefinition] | None = None
    # Whether a live container of the published version exists.
    container_running: bool = False
    # Why the live state could not be read (runner down, no runner configured); None when it was.
    live_error: str | None = None


class ServiceDaemonsRestartResponse(BaseModel):
    service_id: UUID
    # How many live containers were ended (the next call starts a fresh one).
    containers_ended: int


class ServiceContainerStopResponse(BaseModel):
    id: UUID
    service_id: UUID
    # False when the container had already ended.
    stopped: bool


class ServiceStorageDeleteResponse(BaseModel):
    """`POST /services/{id}/storage/delete`: the service's stored data is gone (its sandboxes
    were stopped first; the next call starts with an empty folder). `deleted` is False when the
    runner had no folder; `deleted_bytes` what it held when last measured (None: unknown)."""

    service_id: UUID
    deleted: bool
    deleted_bytes: int | None = None


class ServiceStatusResponse(BaseModel):
    """Where a service stands, in one read: its image and the latest build (with
    the build's log tail and error), the draft's extraction (with the line its
    error names), what is published, the secrets still missing and the live
    containers. What the Admin Assistant reads to say why a service does not work
    yet; the Status tab shows the same facts."""

    service_id: UUID
    display_name: str
    enabled: bool
    image_status: ImageStatus
    image_hash: str
    latest_build: ServiceBuildResponse | None = None
    draft_revision: ServiceRevisionSummary | None = None
    latest_revision: ServiceRevisionSummary | None = None
    published_revision: ServiceRevisionSummary | None = None
    has_unpublished_changes: bool = True
    # The latest version's extraction error, and the line of the source it
    # names (``(line N)`` in the text), when it names one.
    extraction_error: str | None = None
    extraction_error_line: int | None = None
    missing_secrets: list[str] = []
    containers: list[ServiceContainerSummary] = []
    # The kept-open processes of a `per_user` service; empty for any other.
    sessions: list[ServiceSessionSummary] = []


class ServiceRefusal(BaseModel):
    """A refused service definition - the 422 ``detail``, in the ``{code,
    field, message}`` shape of ``ExecutionEnvironmentRefusal``."""

    code: ServiceRefusalCode
    field: str | None = None
    message: str


class ServiceRefusalResponse(BaseModel):
    """The 422 body of the create/patch routes."""

    detail: ServiceRefusal


#: ``responses=`` for the create/patch routes.
SERVICE_REFUSAL_RESPONSES: dict[int | str, dict[str, object]] = {
    422: {"model": ServiceRefusalResponse, "description": "The service definition was refused."}
}
