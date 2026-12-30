"""The definition format and the import/export API schemas.

A **definition** describes an importable workspace (an execution environment) or
service: ``definition.yaml`` holds these models' fields, a service's code is its
entry file beside it. **These Pydantic models are the source of truth** of the
format; ``backend/definitions/definition.v1.json`` is the JSON Schema generated
from them (``backend/definitions/schema.py``) and a test keeps the two in sync.

What a definition never holds: a secret's value, the OAuth client id or secret, a
static API key, and ``enabled``. A service names the secrets it reads in
``secrets`` (names only); the admin fills the rest in after the import. The field
names are those of ``ServiceCreate`` / ``ExecutionEnvironmentCreate`` (the import
maps them one to one), grouped the way the definition format lists them.

``id`` is an external reference, recorded as provenance (``definition_imports``); it
is never the CollHive record's name (the display name is the only name).

These schemas are serialised to OpenAPI / TypeScript by the codegen pipeline -
never hand-edit the generated output.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    DEFAULT_ENVIRONMENT_HELPER_MAX_BYTES,
    DEFAULT_ENVIRONMENT_HELPER_MAX_COUNT,
    DEFAULT_ENVIRONMENT_IDLE_TIMEOUT_SECONDS,
    DEFAULT_ENVIRONMENT_MAX_INSTANCES,
    DEFAULT_ENVIRONMENT_MAX_LIFETIME_SECONDS,
    DEFAULT_SERVICE_CALL_NPROC,
    DEFAULT_SERVICE_CALL_TIMEOUT_SECONDS,
    DEFAULT_SERVICE_IDLE_TIMEOUT_SECONDS,
    DEFAULT_SERVICE_MAX_CONCURRENT_CALLS,
    DEFAULT_SERVICE_MAX_LIFETIME_SECONDS,
    DEFAULT_SERVICE_MEMORY_MIB,
    DEFAULT_SERVICE_STORAGE_MB,
    DEFAULT_STREAM_MAX_FPS,
    DEFAULT_STREAM_MAX_FRAME_BYTES,
    DEFINITION_README_FILE,
    DEFINITION_YAML_FILE,
    ENVIRONMENT_MAX_FILES,
    HELPER_FILE_MAX_BYTES,
    HELPER_FILES_MAX_COUNT,
    SERVICE_SECRET_NAME_PATTERN,
    SERVICE_SECRETS_MAX,
    SERVICE_STORAGE_MB_MAX,
    SERVICE_STORAGE_MB_MIN,
    STREAM_MAX_FPS_MAX,
    STREAM_MAX_FPS_MIN,
    STREAM_MAX_FRAME_BYTES_MAX,
    STREAM_MAX_FRAME_BYTES_MIN,
    EnvironmentGpu,
)
from backend.db.constants import DEFAULT_MCP_CREDENTIAL_HEADER
from backend.definitions.errors import DefinitionRefusalCode
from backend.environments import helper_files as helper_rules
from backend.environments.definition_settings import (
    SettingsList,
    check_settings,
)
from backend.environments.network_allowlist import validate_network_allowlist
from backend.environments.service_validation import ServiceRefusalCode
from backend.environments.validation import EnvironmentDefinitionError, EnvironmentRefusalCode
from backend.schemas.definition_provenance import DefinitionFileInfo, DefinitionKindName
from backend.schemas.execution_environments import EnvironmentFile, EnvironmentToolSpec
from backend.schemas.mcp_servers import _validate_credential_header
from backend.schemas.service_daemons import DaemonList
from backend.schemas.service_stream import ServiceStreamBlock
from backend.schemas.tool_services import (
    ServiceLifecycleName,
    ServiceNetworkAccessName,
    ServiceRuntimeName,
)
from backend.schemas.workspace_daemons import WorkspaceDaemonList

#: A definition's own id: an external reference, a slug.
DEFINITION_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"
#: Semantic versioning, ``MAJOR.MINOR.PATCH`` with optional pre-release / build.
DEFINITION_VERSION_PATTERN = (
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$"
)
#: A service's entry file: a plain file name at the archive's root.
DEFINITION_ENTRY_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"

DefinitionId = Annotated[str, StringConstraints(pattern=DEFINITION_ID_PATTERN)]
DefinitionVersion = Annotated[
    str, StringConstraints(pattern=DEFINITION_VERSION_PATTERN, max_length=64)
]
SecretName = Annotated[str, StringConstraints(pattern=f"^{SERVICE_SECRET_NAME_PATTERN}$")]


class DefinitionRequires(BaseModel):
    """What the importing CollHive must support."""

    model_config = ConfigDict(extra="forbid")

    definition_schema: int = Field(
        ge=1,
        description=(
            "The definition format version. A service reads 1; a workspace reads 1, 2 when "
            "a tool has a live view, 3 when it has helper files, 4 when it has daemons, 5 when it "
            "has a site allowlist, 6 when a tool takes a secret input (x-collhive-secret) and "
            "7 when it declares settings."
        ),
    )
    context_api: int | None = Field(
        default=None,
        ge=1,
        description=(
            "A service only: the `context` API version its code is written against. A "
            "CollHive with an older one refuses the definition."
        ),
    )


class _DefinitionBase(BaseModel):
    # extra="forbid": a typo or a field this version does not know is a named refusal.
    model_config = ConfigDict(extra="forbid")

    id: DefinitionId = Field(
        description="The definition's own id (a slug): an external reference, never a name."
    )
    name: str = Field(
        min_length=1,
        max_length=200,
        description="The suggested display name; the admin may change it on import.",
    )
    description: str = Field(default="", max_length=2000)
    version: DefinitionVersion = Field(description="Semantic version, e.g. 1.2.0.")
    requires: DefinitionRequires


class DefinitionHelper(BaseModel):
    """A helper file of a workspace or a service, listed in ``definition.yaml``: its bytes are
    the file ``helpers/<path>`` of the version folder (and of the zip), pinned by ``sha256`` and
    ``size``. Text only (UTF-8, no NUL byte)."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        description=(
            "Relative, '/'-separated, up to 4 names of letters, digits, '.', '_' and '-' (none "
            "starting with '.'), at most 200 characters, unique ignoring case; never a "
            "definition file name or a service's entry file."
        )
    )
    sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$", description="The SHA-256 of the file's bytes (lower-case hex)."
    )
    size: int = Field(ge=0, le=HELPER_FILE_MAX_BYTES, description="The file's size in bytes.")
    executable: bool = Field(
        default=False,
        description="Placed executable (0555) instead of read-only (0444). Absent: false.",
    )


def _check_listed_helpers(
    helpers: list[DefinitionHelper], *, reserved: tuple[str, ...], stdio: bool = False
) -> None:
    """The rules of the LIST (the bytes are checked when the files are read): valid, unique
    and non-nested paths, no reserved name, the total size, and no helper for a stdio MCP
    service."""
    if not helpers:
        return
    if stdio:
        raise ValueError(
            "a stdio_mcp service has no helper files (it runs the program its launch spec names)"
        )
    try:
        helper_rules.check_path_set([h.path for h in helpers], reserved=reserved)
        total = sum(h.size for h in helpers)
        if total > helper_rules.HELPER_FILES_MAX_TOTAL_BYTES:
            raise helper_rules.too_large_in_all(total)
    except helper_rules.HelperFileError as exc:
        raise ValueError(str(exc)) from exc


class DefinitionTool(EnvironmentToolSpec):
    """A declared tool of a workspace."""

    model_config = ConfigDict(extra="forbid")


class WorkspaceStreamDefinition(BaseModel):
    """The limits of a workspace's tools that have a live view (``live_view: true`` on a tool).
    Needs ``requires.definition_schema`` 2."""

    model_config = ConfigDict(extra="forbid")

    max_fps: int = Field(
        default=DEFAULT_STREAM_MAX_FPS,
        ge=STREAM_MAX_FPS_MIN,
        le=STREAM_MAX_FPS_MAX,
        description="Frames per second a tool may send.",
    )
    max_frame_bytes: int = Field(
        default=DEFAULT_STREAM_MAX_FRAME_BYTES,
        ge=STREAM_MAX_FRAME_BYTES_MIN,
        le=STREAM_MAX_FRAME_BYTES_MAX,
        description="The most bytes one frame may hold.",
    )


class WorkspaceDefinition(_DefinitionBase):
    """An execution environment: what its create takes, minus the display name and
    ``enabled``."""

    kind: Literal["workspace"]
    base_image: str = DEFAULT_ENVIRONMENT_BASE_IMAGE
    packages: list[str] = Field(default=[], description="Debian packages.")
    python_enabled: bool = False
    node_enabled: bool = False
    pip_packages: list[str] = []
    npm_packages: list[str] = []
    allow_install_scripts: bool = False
    files: list[EnvironmentFile] = Field(
        default=[],
        max_length=ENVIRONMENT_MAX_FILES,
        description=(
            "Files fetched when the image is built: each an https:// url pinned "
            "by its sha256, placed read-only at path, or unpacked into the folder path with "
            "unpack (.zip, .tar, .tar.gz, .tgz, .tar.xz, .txz, .tar.bz2). Nothing from them "
            "runs at build time. Absent: none."
        ),
    )
    helpers: list[DefinitionHelper] = Field(
        default=[],
        max_length=HELPER_FILES_MAX_COUNT,
        description=(
            "Helper files placed in the image under /opt/collhive/definition (read-only, "
            "executable when declared): small text files, each the file helpers/<path> beside "
            "this one, pinned by sha256 and size. Needs requires.definition_schema 3. Absent: "
            "none; when a record is updated from a newer version, absent removes them."
        ),
    )
    daemons: WorkspaceDaemonList | None = Field(
        default=None,
        description=(
            "Long-running processes (at most 4) started with every session's sandbox and kept "
            "up between tool calls; the tools reach them on localhost. Each session has its own "
            "daemons, so one may hold that employee's state. Their memory_mib and max_processes "
            "count inside the sandbox's own limits. When a running command is stopped the "
            "daemons restart; when it times out they keep running. Needs "
            "requires.definition_schema 4. Absent: none; when a record is updated from a "
            "newer version, absent removes them."
        ),
    )
    internet_access: bool = False
    network_allowlist: list[str] | None = Field(
        default=None,
        description=(
            "The sites internet_access is limited to: host names (`portal.example.com`) or "
            "one-level wildcards (`*.example.com`), at most 64, never a port or an IP address. "
            "Needs internet_access and requires.definition_schema 5. Absent: the whole public "
            "web. It is a suggestion: an import sets it, the admin may change it, and an update "
            "from a newer version keeps the admin's list (and says when the definition's differs)."
        ),
    )
    exec_tool_enabled: bool = False
    idle_timeout_seconds: int = DEFAULT_ENVIRONMENT_IDLE_TIMEOUT_SECONDS
    max_lifetime_seconds: int = DEFAULT_ENVIRONMENT_MAX_LIFETIME_SECONDS
    max_instances: int = DEFAULT_ENVIRONMENT_MAX_INSTANCES
    helper_max_count: int = DEFAULT_ENVIRONMENT_HELPER_MAX_COUNT
    helper_max_bytes: int = DEFAULT_ENVIRONMENT_HELPER_MAX_BYTES
    cpus: int | None = Field(
        default=None,
        description=(
            "The CPUs one sandbox asks for. Absent: the runner's default. Importing onto a "
            "runner whose maximum is lower is refused."
        ),
    )
    memory_mib: int | None = Field(
        default=None,
        description="The memory one sandbox asks for, in MiB. Absent: the runner's default.",
    )
    work_mib: int | None = Field(
        default=None,
        description=(
            "The /work space one sandbox asks for, in MiB (memory-backed: it and /tmp leave at "
            "least 768 MiB of the memory). Absent: the runner's default."
        ),
    )
    gpu: EnvironmentGpu = Field(
        default=EnvironmentGpu.NONE,
        description=(
            "The GPU one sandbox asks for: none (the default), any (whichever is free), nvidia, "
            "amd or intel. Runs only on a runner dedicated to GPU sandboxes that reports a "
            "matching GPU; importing onto any other is refused. One GPU per session."
        ),
    )
    stream: WorkspaceStreamDefinition | None = Field(
        default=None,
        description=(
            "The rate and frame-size limits of the tools with `live_view: true`. Needs "
            "requires.definition_schema 2. Absent: the defaults; when a record is updated from "
            "a newer version, absent leaves the record's own limits."
        ),
    )
    settings: SettingsList | None = Field(
        default=None,
        description=(
            "Values an admin sets in Studio and every call gets: at most 32, each with a name, a "
            "label, a type (boolean, integer, number, choice, text, list or secret), its limits "
            "and a default (a secret has none). A declared tool reads COLLHIVE_SETTING_<NAME> in "
            "its environment; a secret setting arrives on the tool's stdin, so a workspace with "
            "one offers no command tool, file writing or helpers. Needs "
            "requires.definition_schema 7. Absent: none; when a record is updated from a newer "
            "version, absent removes the declaration (the values are kept, unused)."
        ),
    )
    tools: list[DefinitionTool] = []

    @field_validator("settings")
    @classmethod
    def _settings_rules(cls, v: SettingsList | None) -> SettingsList | None:
        return check_settings(v)

    @model_validator(mode="after")
    def _no_context_api(self) -> WorkspaceDefinition:
        if self.requires.context_api is not None:
            raise ValueError("requires.context_api belongs to a service, not a workspace")
        return self

    @model_validator(mode="after")
    def _helpers_listed_well(self) -> WorkspaceDefinition:
        _check_listed_helpers(self.helpers, reserved=())
        return self

    @model_validator(mode="after")
    def _sites_listed_well(self) -> WorkspaceDefinition:
        try:
            validate_network_allowlist(self.network_allowlist, internet_access=self.internet_access)
        except EnvironmentDefinitionError as exc:
            raise ValueError(str(exc)) from exc
        return self


class ServiceStorageDefinition(BaseModel):
    """A service's optional persistent data folder. Absent from a definition means no folder
    (what every earlier definition meant). The folder is one per service, shared by every
    employee's calls and every published version; it is kept when the container is removed,
    idle, restarted or replaced, and removed only with the service. The service's code finds
    it at the path in the ``COLLHIVE_DATA_DIR`` environment variable."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    size_mb: int = Field(
        default=DEFAULT_SERVICE_STORAGE_MB,
        ge=SERVICE_STORAGE_MB_MIN,
        le=SERVICE_STORAGE_MB_MAX,
        description="The most the folder may hold (MB). CollHive measures it and locks writes "
        "above it.",
    )


class ServiceDefinition(_DefinitionBase):
    """A service: what its create takes, minus the display name, ``enabled``, the
    OAuth client id and secret. The code is the ``entry`` file beside the
    definition, never a field."""

    kind: Literal["service"]
    runtime: ServiceRuntimeName
    entry: str = Field(
        pattern=DEFINITION_ENTRY_PATTERN,
        description="The entry file's name: a file at the root of the archive.",
    )
    base_image: str = DEFAULT_ENVIRONMENT_BASE_IMAGE
    packages: list[str] = Field(default=[], description="Debian packages.")
    pip_packages: list[str] = []
    npm_packages: list[str] = []
    files: list[EnvironmentFile] = Field(
        default=[],
        max_length=ENVIRONMENT_MAX_FILES,
        description=(
            "Files fetched when the image is built: each an https:// url pinned by its "
            "sha256, placed read-only at path, or unpacked into the folder path with unpack "
            "(.zip, .tar, .tar.gz, .tgz, .tar.xz, .txz, .tar.bz2). Nothing from them runs at "
            "build time. Needs requires.context_api 3. Absent: none."
        ),
    )
    helpers: list[DefinitionHelper] = Field(
        default=[],
        max_length=HELPER_FILES_MAX_COUNT,
        description=(
            "Helper files written beside the entry file when the service runs (read-only, "
            "executable when declared): small text files, each the file helpers/<path> beside "
            "this one, pinned by sha256 and size. A Python service imports them, a Node service "
            "imports them with a relative path. Needs requires.context_api 6; not for a "
            "stdio_mcp service. Absent: none; when a record is updated from a newer version, "
            "absent removes them."
        ),
    )
    allow_install_scripts: bool = False
    network_allowlist: list[str] = Field(
        default=[],
        description="Where the service may connect (network_access 'allowlist'). Empty otherwise.",
    )
    network_access: ServiceNetworkAccessName | None = Field(
        default=None,
        description=(
            "'none', 'allowlist' (network_allowlist) or 'public_web' (any public website on "
            "ports 80 and 443; the service then has auth none and declares no secrets). Absent: "
            "'allowlist' when network_allowlist has entries, else 'none'."
        ),
    )
    # Auth: the settings, never a credential or a client.
    auth_type: Literal["none", "static_api_key", "oauth"] = "none"
    credential_scope: Literal["shared", "per_user"] = "per_user"
    credential_scheme: Literal["bearer", "basic", "header"] = "bearer"
    credential_header: str = DEFAULT_MCP_CREDENTIAL_HEADER
    oauth_authorize_url: str | None = None
    oauth_token_url: str | None = None
    oauth_scopes: list[str] | None = None
    # Limits.
    call_timeout_seconds: int = DEFAULT_SERVICE_CALL_TIMEOUT_SECONDS
    max_concurrent_calls: int = DEFAULT_SERVICE_MAX_CONCURRENT_CALLS
    memory_mib: int = DEFAULT_SERVICE_MEMORY_MIB
    call_nproc: int | None = Field(
        default=None,
        description=(
            "The threads (and processes) one call may hold, 64 to 512. Absent: 64. A headless "
            "browser needs about 130 per call."
        ),
    )
    cpus: int | None = Field(
        default=None,
        description=(
            "The CPUs the service's container asks for. Absent: the runner's default. Importing "
            "onto a runner whose maximum is lower is refused."
        ),
    )
    idle_timeout_seconds: int = DEFAULT_SERVICE_IDLE_TIMEOUT_SECONDS
    max_lifetime_seconds: int = DEFAULT_SERVICE_MAX_LIFETIME_SECONDS
    # The process lifecycle: `per_call` starts a fresh process for every call,
    # `per_user` keeps one open per employee and credential (only a stdio MCP service may).
    # Absent (any of the four) = what the runtime defaults to when imported as a NEW record (a
    # stdio MCP service keeps a process per employee, 10 minutes idle, 1 hour at most) and
    # "keep the record's own" when it updates one.
    lifecycle: ServiceLifecycleName | None = None
    session_idle_seconds: int | None = None
    session_max_lifetime_seconds: int | None = None
    max_warm_sessions: int | None = None
    storage: ServiceStorageDefinition | None = Field(
        default=None,
        description=(
            "An optional persistent data folder (enabled, size_mb) at the path in "
            "COLLHIVE_DATA_DIR. Absent: no folder; when a record is updated from a newer "
            "version, absent leaves the record's own setting."
        ),
    )
    daemons: DaemonList | None = Field(
        default=None,
        description=(
            "Long-running processes (at most 4) started with the service's container and kept up "
            "between calls; the service's calls reach them on localhost. Each is shared by every "
            "employee. Needs requires.context_api 3. Absent: none; when a record is updated from "
            "a newer version, absent leaves the record's own setting."
        ),
    )
    stream: ServiceStreamBlock | None = Field(
        default=None,
        description=(
            "A live view: the tools that stream JPEG frames and status lines to the chat while "
            "they run, with the limits. Needs requires.context_api 4. With daemons it needs "
            "daemon_safe: true. Absent: none; when a record is updated from a newer version, "
            "absent leaves the record's own setting."
        ),
    )
    secrets: list[SecretName] = Field(
        default=[],
        max_length=SERVICE_SECRETS_MAX,
        description="The names of the secrets the code reads. Never their values.",
    )
    settings: SettingsList | None = Field(
        default=None,
        description=(
            "Values an admin sets in Studio and every call gets: at most 32, each with a name, a "
            "label, a type (boolean, integer, number, choice, text, list or secret), its limits "
            "and a default (a secret has none). The code reads context.settings['NAME'] (typed) "
            "and, for a secret, context.secrets['NAME']. A stdio_mcp service takes only secret "
            "settings (its secrets, declared). Needs requires.context_api 8. Absent: none; when "
            "a record is updated from a newer version, absent removes the declaration (the "
            "values are kept, unused)."
        ),
    )

    @field_validator("settings")
    @classmethod
    def _settings_rules(cls, v: SettingsList | None) -> SettingsList | None:
        return check_settings(v)

    @model_validator(mode="after")
    def _stdio_settings_are_secrets(self) -> ServiceDefinition:
        if self.runtime == "stdio_mcp" and any(s.type != "secret" for s in self.settings or []):
            raise ValueError(
                "a stdio_mcp service takes only secret settings (its secrets, declared)"
            )
        return self

    @field_validator("credential_header")
    @classmethod
    def _check_credential_header(cls, v: str) -> str:
        return _validate_credential_header(v)

    @field_validator("entry")
    @classmethod
    def _entry_not_reserved(cls, v: str) -> str:
        if v in {DEFINITION_YAML_FILE, DEFINITION_README_FILE}:
            raise ValueError("the entry file cannot be the definition or the README")
        return v

    @model_validator(mode="after")
    def _context_api_required(self) -> ServiceDefinition:
        if self.requires.context_api is None:
            raise ValueError("requires.context_api is required for a service")
        return self

    @model_validator(mode="after")
    def _helpers_listed_well(self) -> ServiceDefinition:
        _check_listed_helpers(
            self.helpers,
            reserved=(self.entry, *helper_rules.reserved_for_runtime(self.runtime)),
            stdio=self.runtime == "stdio_mcp",
        )
        return self

    @model_validator(mode="after")
    def _stdio_package_is_in_the_launch_spec(self) -> ServiceDefinition:
        # A service that runs an existing stdio MCP server: its entry
        # file is the launch spec, which names the one pinned package, so the pip / npm
        # lists would only repeat (and could contradict) it.
        if self.runtime == "stdio_mcp" and self.files:
            raise ValueError("a stdio_mcp service cannot have build-time files")
        if self.runtime == "stdio_mcp" and (self.pip_packages or self.npm_packages):
            raise ValueError(
                "a stdio_mcp service names its package in the launch spec (the entry file): "
                "leave pip_packages and npm_packages empty"
            )
        return self


Definition = Annotated[WorkspaceDefinition | ServiceDefinition, Field(discriminator="kind")]
DEFINITION_ADAPTER: TypeAdapter[WorkspaceDefinition | ServiceDefinition] = TypeAdapter(Definition)


# --- the API -------------------------------------------------------------------------------


class DefinitionRefusal(BaseModel):
    """A refused definition file or export query - the 422 ``detail``, in the
    ``{code, field, message}`` shape of the service and environment refusals.
    ``code`` is the definition's own, or the service's / environment's when the
    same validators that create the record refuse it; ``field`` is a path into the
    definition (``tools[0].argv_template``) or None."""

    code: DefinitionRefusalCode | ServiceRefusalCode | EnvironmentRefusalCode
    field: str | None = None
    message: str


class DefinitionRefusalResponse(BaseModel):
    detail: DefinitionRefusal


DEFINITION_REFUSAL_RESPONSES: dict[int | str, dict[str, object]] = {
    422: {"model": DefinitionRefusalResponse, "description": "The definition was refused."}
}


class DefinitionSettingNeed(BaseModel):
    """One declared setting in a definition's needs."""

    name: str
    label: str
    type: str
    required: bool = False


class DefinitionNeeds(BaseModel):
    """What importing the definition asks of the admin and the host: shown in the
    preview, read from the definition."""

    pip_packages: list[str] = []
    npm_packages: list[str] = []
    packages: list[str] = []
    allow_install_scripts: bool = False
    # A workspace's pinned build-time files, downloaded when its image is built.
    files: list[EnvironmentFile] = []
    # The helper files the definition carries (path, size, executable flag).
    helpers: list[DefinitionHelper] = []
    # A service: the hosts it may reach, and whether it may reach any public website
    # (none | allowlist | public_web). A workspace: whether it has the internet, and the sites
    # that access is limited to (empty: the whole public web).
    network_allowlist: list[str] = []
    network_access: ServiceNetworkAccessName | None = None
    # A service's threads per call.
    call_nproc: int = DEFAULT_SERVICE_CALL_NPROC
    # A service's persistent data folder: whether it asks for one and its size (MB).
    storage_enabled: bool = False
    storage_size_mb: int | None = None
    # A service's daemons: the names of the long-running processes it asks to keep up.
    daemons: list[str] = []
    # The tools that ask for a live view (a service's `stream.tools`, a workspace's tools with
    # `live_view`).
    live_view_tools: list[str] = []
    # The size the definition asks for, None where it states none (the
    # runner's default applies). A workspace: CPUs, memory and /work space (MiB). A service: its
    # CPUs, and its memory (always stated).
    cpus: int | None = None
    memory_mib: int | None = None
    work_mib: int | None = None
    # The GPU a workspace asks for; none where it asks for none.
    gpu: EnvironmentGpu = EnvironmentGpu.NONE
    internet_access: bool = False
    # none | static_api_key | oauth (a service).
    auth_type: str | None = None
    # none | per_user | shared: whose credential a sign-in uses.
    credential_scope: str | None = None
    secrets: list[str] = []
    # The settings the definition declares: each one's name, label and type, and whether an admin
    # must set it before a call works ("Needs setup"). Values and secrets are set after the
    # import, in Studio.
    settings: list[DefinitionSettingNeed] = []
    # A workspace's declared tools. A service's are read from its code after the build.
    tools: list[str] = []
    tools_read_from_code: bool = False


class DefinitionPreviewResponse(BaseModel):
    """What a definition file is and needs. Nothing was written."""

    kind: DefinitionKindName
    id: str
    name: str
    description: str
    version: str
    requires: DefinitionRequires
    # False when this CollHive cannot run it (a newer `context` API): the preview still
    # shows it, an import refuses it. `incompatible` says why.
    compatible: bool
    incompatible: DefinitionRefusal | None = None
    files: list[DefinitionFileInfo]
    # A service's entry file, verbatim (read-only in the UI).
    source: str | None = None
    entry: str | None = None
    needs: DefinitionNeeds


class DefinitionImportResponse(BaseModel):
    kind: DefinitionKindName
    server_id: UUID


class DefinitionImportConflict(BaseModel):
    """The 409 body of an import whose display name is taken: the UI keeps the preview
    open and asks for another name."""

    code: Literal["display_name_taken"]
    message: str


def definition_json(definition: WorkspaceDefinition | ServiceDefinition) -> dict[str, Any]:
    """The definition as plain JSON, ``kind`` first, in field order."""
    body = definition.model_dump(mode="json")
    if body.get("network_access") is None:
        # Absent means derived from the allowlist: leave the key out so an older
        # CollHive, which does not know the field, still reads the file.
        body.pop("network_access", None)
    if body.get("call_nproc") is None:
        # Absent means the default 64: the key stays out unless it is set, so an
        # older CollHive, which does not know the field, still reads an ordinary definition.
        body.pop("call_nproc", None)
    for size in ("cpus", "memory_mib", "work_mib"):
        if body.get(size) is None:
            # Absent means the runner's default: the key stays out unless
            # it is set, so an older CollHive still reads a definition that states no size.
            body.pop(size, None)
    storage = body.get("storage")
    if storage is None or not storage.get("enabled"):
        # Absent means no data folder: the key stays out unless a folder is asked for, so an
        # older CollHive, which does not know the field, still reads an ordinary definition.
        body.pop("storage", None)
    if body.get("daemons") is None:
        # Absent means no daemons: the key stays out unless there are some, so an older
        # CollHive, which does not know the field, still reads an ordinary definition.
        body.pop("daemons", None)
    if body.get("stream") is None or not (body["stream"] or {}).get("tools"):
        # Absent means no live view: the key stays out unless a tool streams, so an older
        # CollHive, which does not know the field, still reads an ordinary definition. (A
        # workspace's block has no tools: it stays only while one of its tools streams.)
        if body.get("kind") != "workspace" or not any(
            t.get("live_view") for t in body.get("tools") or []
        ):
            body.pop("stream", None)
    for tool in body.get("tools") or []:
        if not tool.get("live_view"):
            # Absent means no live view: older CollHives read the tool unchanged.
            tool.pop("live_view", None)
    if not body.get("helpers"):
        # Absent means no helper files: the key stays out unless there are some, so an older
        # CollHive still reads an ordinary definition.
        body.pop("helpers", None)
    for helper in body.get("helpers") or []:
        if not helper.get("executable"):
            helper.pop("executable", None)
    if not body.get("files"):
        # Absent means no files: the key stays out unless there are some, so an
        # older CollHive still reads an ordinary workspace.
        body.pop("files", None)
    if body.get("network_allowlist") is None:
        # Absent means the whole public web: the key stays out unless the workspace is limited to
        # some sites, so an older CollHive still reads an ordinary workspace.
        body.pop("network_allowlist", None)
    if not body.get("settings"):
        # Absent means no settings: the key stays out unless some are declared, so an older
        # CollHive still reads an ordinary definition.
        body.pop("settings", None)
    if body.get("gpu") == EnvironmentGpu.NONE:
        # Absent means no GPU: the key stays out unless one is asked for, so an
        # older CollHive still reads an ordinary workspace.
        body.pop("gpu", None)
    return {"kind": body.pop("kind"), **body}
