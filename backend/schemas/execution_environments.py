"""Pydantic schemas for the admin execution-environments API.

Request bodies carry types only: every rule (bounds, package names, the
tool and argv rules) is checked by the service
(``backend/services/execution_environments.py`` via
``backend/environments/validation.py``), so the REST adapter and the Admin
Assistant refuse alike, with the structured ``ExecutionEnvironmentRefusal``.

These schemas are serialised to OpenAPI / TypeScript by the codegen
pipeline — never hand-edit the generated output.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, computed_field

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    DEFAULT_ENVIRONMENT_HELPER_MAX_BYTES,
    DEFAULT_ENVIRONMENT_HELPER_MAX_COUNT,
    DEFAULT_ENVIRONMENT_IDLE_TIMEOUT_SECONDS,
    DEFAULT_ENVIRONMENT_MAX_INSTANCES,
    DEFAULT_ENVIRONMENT_MAX_LIFETIME_SECONDS,
    DEFAULT_ENVIRONMENT_TOOL_TIMEOUT_SECONDS,
    DEFAULT_STREAM_MAX_FPS,
    DEFAULT_STREAM_MAX_FRAME_BYTES,
    EnvironmentGpu,
)
from backend.environments.definition_settings import CheckedSettingsList, SettingDeclaration
from backend.environments.validation import EnvironmentRefusalCode
from backend.schemas._tool_source_create import RefusesNameField
from backend.schemas.definition_provenance import DefinitionProvenance, UpdateAvailable
from backend.schemas.helper_files import HelperFileBody, HelperFileSummary
from backend.schemas.sandbox_runners import SandboxRunnerRef
from backend.schemas.workspace_daemons import WorkspaceDaemonDefinition, WorkspaceDaemonsBody


def _empty_object_schema() -> dict[str, Any]:
    return {"type": "object", "properties": {}}


class ArgvGroup(BaseModel):
    """An "only when" group of argv tokens: its tokens are
    included only when ``when``'s condition holds — an optional parameter
    is given, or a boolean parameter is true. Groups do not nest."""

    model_config = ConfigDict(extra="forbid")

    when: str = Field(
        description=(
            "The parameter the group depends on: an optional parameter (included when "
            "given) or a boolean one (included when true)."
        )
    )
    tokens: list[str] = Field(
        description="One or more argv tokens, each with the same {param} placeholder syntax."
    )


#: One argv-template item: a token, or an "only when" group.
ArgvItem = str | ArgvGroup


def argv_template_json(template: list[ArgvItem]) -> list[str | dict[str, Any]]:
    """The template as stored and validated: plain JSON (a group as a dict)."""
    return [item if isinstance(item, str) else item.model_dump() for item in template]


class EnvironmentToolSpec(BaseModel):
    """One declared tool, as written. Its position is its index in the
    list it is sent in."""

    name: str
    description: str = ""
    input_schema: dict[str, Any] = Field(
        default_factory=_empty_object_schema,
        description=(
            "A JSON-Schema object; each property a simple type (string, integer, number, boolean)."
        ),
    )
    argv_template: list[ArgvItem] = Field(
        description=(
            "The command as argv items (no shell): each a token, or an 'only when' group "
            '{"when": "<param>", "tokens": [...]}. The first item is the program, a fixed '
            "token. {param} placeholders name input_schema properties; {{ and }} are literal "
            "braces. A boolean parameter is only a group's condition, never a placeholder."
        )
    )
    timeout_seconds: int = DEFAULT_ENVIRONMENT_TOOL_TIMEOUT_SECONDS
    read_only: bool = False
    destructive: bool = False
    live_view: bool = Field(
        default=False,
        description=(
            "The tool shows the employee a live view (JPEG frames and status lines it sends "
            "while it runs). Off by default; limited by the environment's stream_max_fps and "
            "stream_max_frame_bytes."
        ),
    )


class EnvironmentToolResponse(EnvironmentToolSpec):
    position: int

    @computed_field  # type: ignore[prop-decorator]
    @property
    def takes_secret(self) -> list[str]:
        """The inputs that take a secret the employee types (``x-collhive-secret``): the assistant
        never sees the value; empty for a tool that takes none."""
        from backend.environments.manifest import declared_secret_inputs

        return declared_secret_inputs(self.input_schema)


class EnvironmentFile(BaseModel):
    """A pinned build-time file: fetched over https when the image is built,
    checked against its SHA-256 (a mismatch fails the build) and placed read-only at ``path``,
    or, with ``unpack``, extracted into the folder ``path`` by CollHive's own build code. Nothing
    from these files runs while the image is built. The rules are
    ``backend.environments.build_files``'s, applied by the service."""

    model_config = ConfigDict(extra="forbid")

    url: str = Field(description="An https:// address, public, with no credentials in it.")
    sha256: str = Field(description="The file's SHA-256: 64 lower-case hex characters.")
    path: str = Field(
        description=(
            "Where it goes in the image: an absolute path under /opt/ or /usr/local/share/ "
            "(never /opt/collhive/). With unpack, the folder the archive is extracted into."
        )
    )
    unpack: bool = Field(
        default=False,
        description=(
            "Extract the archive (.zip, .tar, .tar.gz, .tgz, .tar.xz, .txz or .tar.bz2, by the "
            "address's suffix) into the folder path."
        ),
    )
    strip_components: int = Field(
        default=0,
        description=(
            "With unpack: drop this many leading folders from every member, 0 to 3, as "
            "tar --strip-components does (a member left with no name is skipped)."
        ),
    )


class EnvironmentBuildFile(EnvironmentFile):
    """A file of a build, with the bytes the build downloaded (null before it finished, or
    when it failed)."""

    size: int | None = None


class ExecutionEnvironmentCreate(RefusesNameField):
    # display_name is the only name (unique across every tool
    # source); a stray ``name`` is a 422, not silently ignored.
    display_name: str
    enabled: bool = True
    # The sandbox runner it runs on (its sandboxes, its image). Null = follow the
    # default runner. A definition never names a runner; an import takes one as a separate
    # argument (default: the default runner).
    runner_id: UUID | None = None
    # The size its sandboxes ask for (MiB for memory and work space). Null =
    # the runner's default; a value above the runner's maximum is refused (422), never clamped.
    # `/work` and `/tmp` are memory-backed: the work space plus 256 MiB leaves at least 768 MiB of
    # the memory for programs.
    cpus: int | None = None
    memory_mib: int | None = None
    work_mib: int | None = None
    # The GPU its sandboxes ask for: none (default), any (whichever is free), nvidia,
    # amd or intel. Allowed only on a runner dedicated to GPU sandboxes that reports a matching GPU
    # (422 naming the reason); one GPU per session, never queued (a busy GPU refuses the start).
    gpu: EnvironmentGpu = EnvironmentGpu.NONE
    base_image: str = DEFAULT_ENVIRONMENT_BASE_IMAGE
    packages: list[str] = []
    # The Python / Node.js boxes, their package lists (a non-empty
    # list needs its box on), and the install-scripts switch.
    python_enabled: bool = False
    node_enabled: bool = False
    pip_packages: list[str] = []
    npm_packages: list[str] = []
    allow_install_scripts: bool = False
    # Files fetched when the image is built, each pinned by its SHA-256. At most
    # 32; changing any of them rebuilds the image.
    files: list[EnvironmentFile] = []
    # Helper files: small text files placed under /opt/collhive/definition in the image (at most
    # 32, 256 KiB each, 1 MiB in all); changing one rebuilds the image.
    helper_files: list[HelperFileBody] = []
    # Daemons: long-running processes (at most 4) started with every session's sandbox and kept up
    # between calls (their memory and processes are counted inside the sandbox's own); changing
    # them rebuilds the image.
    daemons: WorkspaceDaemonsBody = []
    # Settings: values an admin sets in Studio that every call of a declared tool gets (at most
    # 32; the rules are `backend/environments/definition_settings.py`). A secret setting makes the
    # workspace take secrets (no command tool, file writing or helpers). Changing the declaration
    # rebuilds the image.
    settings: CheckedSettingsList | None = None
    internet_access: bool = False
    # The sites a workspace with internet access may reach: null = the whole public web; a list =
    # only these hosts (`host` or `*.host`, at most 64; no port, no IP address). Needs
    # `internet_access`. Applies to the next session: a live one keeps the rule it started with.
    network_allowlist: list[str] | None = None
    exec_tool_enabled: bool = False
    idle_timeout_seconds: int = DEFAULT_ENVIRONMENT_IDLE_TIMEOUT_SECONDS
    max_lifetime_seconds: int = DEFAULT_ENVIRONMENT_MAX_LIFETIME_SECONDS
    max_instances: int = DEFAULT_ENVIRONMENT_MAX_INSTANCES
    helper_max_count: int = DEFAULT_ENVIRONMENT_HELPER_MAX_COUNT
    helper_max_bytes: int = DEFAULT_ENVIRONMENT_HELPER_MAX_BYTES
    # The limits of every tool with a live view: frames per second (1 to 30) and the bytes of one
    # frame (16 KiB to 2 MiB).
    stream_max_fps: int = DEFAULT_STREAM_MAX_FPS
    stream_max_frame_bytes: int = DEFAULT_STREAM_MAX_FRAME_BYTES
    tools: list[EnvironmentToolSpec] = []


class BlockedSiteResponse(BaseModel):
    """A host a workspace's site list refused: how often, and when it was first and last seen.
    ``allowed_now``: the list covers it today (added since)."""

    host: str
    count: int
    first_seen: datetime
    last_seen: datetime
    allowed_now: bool = False


class BlockedSitesResponse(BaseModel):
    """``GET .../blocked-sites``: the refused hosts of a workspace, newest first, and whether it
    has a site list at all (the card shows only when it has)."""

    list_set: bool
    sites: list[BlockedSiteResponse]


class ExecutionEnvironmentPatch(BaseModel):
    """Only the fields sent change. ``tools``, when sent, REPLACES the whole
    declared-tool list (in the order given)."""

    display_name: str | None = None
    enabled: bool | None = None
    # The one field where an explicit null is a value, not "unchanged": it means
    # "follow the default runner". Changing it ends the environment's live sessions on the old
    # runner and queues its build on the new one.
    runner_id: UUID | None = None
    # The size its sandboxes ask for (MiB for memory and work space). Like
    # the runner, an explicit null here clears it (the runner's default applies); a value above
    # the runner's maximum is refused (422), never clamped.
    # `/work` and `/tmp` are memory-backed: the work space plus 256 MiB leaves at least 768 MiB of
    # the memory for programs.
    cpus: int | None = None
    memory_mib: int | None = None
    work_mib: int | None = None
    # See ExecutionEnvironmentCreate. Null is "unchanged".
    gpu: EnvironmentGpu | None = None
    base_image: str | None = None
    packages: list[str] | None = None
    python_enabled: bool | None = None
    node_enabled: bool | None = None
    pip_packages: list[str] | None = None
    npm_packages: list[str] | None = None
    allow_install_scripts: bool | None = None
    # Replaces the whole list when sent ([] clears it); null is "unchanged".
    files: list[EnvironmentFile] | None = None
    # Replaces the whole list when sent ([] clears it); null is "unchanged".
    helper_files: list[HelperFileBody] | None = None
    # Replaces the whole list when sent ([] clears it); null is "unchanged".
    daemons: WorkspaceDaemonsBody | None = None
    # Replaces the whole declaration when sent ([] removes it); null is "unchanged". The admin's
    # values are kept by name.
    settings: CheckedSettingsList | None = None
    internet_access: bool | None = None
    # The other field where an explicit null is a value: it removes the list (the whole public
    # web). Absent = unchanged; a list replaces the current one.
    network_allowlist: list[str] | None = None
    exec_tool_enabled: bool | None = None
    idle_timeout_seconds: int | None = None
    max_lifetime_seconds: int | None = None
    max_instances: int | None = None
    helper_max_count: int | None = None
    helper_max_bytes: int | None = None
    stream_max_fps: int | None = None
    stream_max_frame_bytes: int | None = None
    tools: list[EnvironmentToolSpec] | None = None


#: An environment's image, for its CURRENT image hash: ``none`` (never
#: built), ``building`` (a build of this hash is queued or running),
#: ``ready`` (a build of this hash succeeded and its image is in place),
#: ``failed`` (the latest finished build of this hash failed), ``stale``
#: (only an image of an earlier definition exists).
ImageStatus = Literal["none", "building", "ready", "failed", "stale"]
EnvironmentBuildStatusName = Literal["queued", "running", "succeeded", "failed"]


class InstalledPackageResponse(BaseModel):
    name: str
    version: str


class InstalledPackagesResponse(BaseModel):
    """The versions a succeeded build installed: what the
    environment page shows and the model is told. Requested packages and
    their dependencies, each list in name order."""

    pip: list[InstalledPackageResponse] = []
    npm: list[InstalledPackageResponse] = []


class EnvironmentBuildSummary(BaseModel):
    """One image build job, without its log."""

    id: UUID
    environment_id: UUID
    image_hash: str
    # The runner the build ran (or runs) on; None for the implicit dev runner.
    runner_id: UUID | None = None
    status: EnvironmentBuildStatusName
    error: str | None = None
    requested_by: UUID | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None


class EnvironmentBuildResponse(EnvironmentBuildSummary):
    """One build with what it built and its bounded log tail."""

    base_image: str
    packages: list[str]
    python_enabled: bool = False
    node_enabled: bool = False
    pip_packages: list[str] = []
    npm_packages: list[str] = []
    allow_install_scripts: bool = False
    # The pinned build-time files this build fetched (frozen with the definition),
    # each with the bytes it downloaded once the build succeeded.
    files: list[EnvironmentBuildFile] = []
    installed: InstalledPackagesResponse | None = None
    image: str = Field(description="The image tag: collhive-env/<environment_id>:<image_hash>.")
    image_id: str | None = None
    log_tail: str | None = None
    image_removed_at: datetime | None = None


#: The test button's badge: ``untested`` (no
#: finished test run), ``passed`` / ``failed`` (the latest finished run, of
#: the current definition), ``stale`` (the latest finished run tested an
#: earlier definition — the image or a tool changed since).
EnvironmentTestBadge = Literal["untested", "passed", "failed", "stale"]
EnvironmentTestStatusName = Literal["queued", "running", "passed", "failed"]
EnvironmentTestCheckKind = Literal["build", "sandbox", "tool", "exec", "files"]


class EnvironmentTestCheck(BaseModel):
    """One check of a test run: ``build`` (the image), ``sandbox`` (booting
    it), ``tool`` (``command -v`` of a declared tool's program), ``exec``
    (the exec built-in runs ``true``), ``files`` (a write_file + read_file
    round trip under /work)."""

    check: EnvironmentTestCheckKind
    name: str
    ok: bool
    detail: str = ""


class EnvironmentTestSummary(BaseModel):
    """One test run, without its per-check results."""

    id: UUID
    environment_id: UUID
    status: EnvironmentTestStatusName
    image_hash: str | None = None
    definition_fingerprint: str | None = None
    error: str | None = None
    requested_by: UUID | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None


class EnvironmentTestResponse(EnvironmentTestSummary):
    """One test run with its checks."""

    build_id: UUID | None = None
    results: list[EnvironmentTestCheck] = []


class ExecutionEnvironmentResponse(BaseModel):
    # The mcp_servers id — what a persona attaches and a profile names.
    id: UUID
    display_name: str
    enabled: bool
    # The environment's own runner choice (null = follows the default) and the runner
    # that resolves to now (the default's, or the in-process dev runner's).
    runner_id: UUID | None = None
    runner: SandboxRunnerRef | None = None
    # The size its sandboxes ask for (MiB for memory and work space). Null =
    # the runner's default; a value above the runner's maximum is refused (422), never clamped.
    # `/work` and `/tmp` are memory-backed: the work space plus 256 MiB leaves at least 768 MiB of
    # the memory for programs.
    cpus: int | None = None
    memory_mib: int | None = None
    work_mib: int | None = None
    # The GPU its sandboxes ask for (none, any, nvidia, amd or intel).
    gpu: EnvironmentGpu = EnvironmentGpu.NONE
    base_image: str
    packages: list[str]
    python_enabled: bool
    node_enabled: bool
    pip_packages: list[str]
    npm_packages: list[str]
    allow_install_scripts: bool
    files: list[EnvironmentFile] = []
    # The helper files' paths, sizes and executable flags (the content is read file by file).
    helper_files: list[HelperFileSummary] = []
    # The daemons the workspace declares (what a new session's sandbox starts).
    daemons: list[WorkspaceDaemonDefinition] = []
    # The settings the workspace declares (the values are read from `.../settings`).
    settings: list[SettingDeclaration] = []
    # A required setting is not set yet: the tools cannot be used until an admin sets it.
    needs_setup: bool = False
    internet_access: bool
    # null = the whole public web; a list = only these hosts (canonical form).
    network_allowlist: list[str] | None = None
    exec_tool_enabled: bool
    idle_timeout_seconds: int
    max_lifetime_seconds: int
    max_instances: int
    helper_max_count: int
    helper_max_bytes: int
    # The limits of every tool with a live view.
    stream_max_fps: int
    stream_max_frame_bytes: int
    tools: list[EnvironmentToolResponse]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def takes_secrets(self) -> bool:
        """A declared tool has a secret input: the workspace then offers no model-written code
        (no command tool, no file writing, no helpers)."""
        from backend.environments.manifest import takes_secrets

        return takes_secrets(
            (t.input_schema for t in self.tools),
            [s.model_dump() for s in self.settings],
        )

    # The synthesised manifest's tool names, in manifest order: the built-ins
    # and the declared tools.
    manifest_tool_names: list[str]
    # The image: the hash of the base image plus the
    # sorted packages (tools excluded), its status, and the latest build.
    image_hash: str
    image_status: ImageStatus
    latest_build: EnvironmentBuildSummary | None = None
    # The build a NEW session starts on - the current
    # definition's succeeded build, else the newest succeeded build of an earlier
    # definition (`using_previous_build`: True while the current definition's own
    # build failed or is still running). None before any build succeeded.
    # `installed` is that build's package versions, null while there is none.
    active_build: EnvironmentBuildSummary | None = None
    using_previous_build: bool = False
    installed: InstalledPackagesResponse | None = None
    # The test button: what a test of the current definition
    # would cover, the badge, and the latest run (finished or not).
    definition_fingerprint: str
    test_status: EnvironmentTestBadge
    latest_test: EnvironmentTestSummary | None = None
    # Live sandboxes (sessions ``starting`` or ``running``), for the list's
    # "N running" badge.
    running_sessions: int
    # Where it was imported from (a definition file), null for a record made by hand.
    imported_from: DefinitionProvenance | None = None
    # A newer version of the imported definition is in a source's cached catalogue.
    update_available: UpdateAvailable | None = None
    created_at: datetime
    updated_at: datetime


class ExecutionEnvironmentRefusal(BaseModel):
    """A refused environment definition — the 422 ``detail``, in the
    ``{code, field, message}`` shape of ``ToolCallLimitError``.
    ``field`` is the path of the offending value (``packages[2]``,
    ``tools[0].argv_template[1]``) or None."""

    code: EnvironmentRefusalCode
    field: str | None = None
    message: str


class ExecutionEnvironmentRefusalResponse(BaseModel):
    """The 422 body of the create/patch routes."""

    detail: ExecutionEnvironmentRefusal


#: ``responses=`` for the create/patch routes.
EXECUTION_ENVIRONMENT_REFUSAL_RESPONSES: dict[int | str, dict[str, object]] = {
    422: {
        "model": ExecutionEnvironmentRefusalResponse,
        "description": "The environment definition was refused.",
    }
}


# --- running sandboxes ----------------------------------------------

EnvironmentSessionOwnerKind = Literal["conversation", "automation_run"]
EnvironmentSessionLiveStatus = Literal["starting", "running"]


class EnvironmentSessionEnvironment(BaseModel):
    id: UUID
    display_name: str


class EnvironmentSessionUser(BaseModel):
    id: UUID
    email: str
    display_name: str


class EnvironmentSessionSummary(BaseModel):
    """One live sandbox, for the admin's running-sandboxes list. It names its
    owner by kind and id only: never a conversation's title or content."""

    id: UUID
    environment: EnvironmentSessionEnvironment
    user: EnvironmentSessionUser
    owner_kind: EnvironmentSessionOwnerKind
    owner_id: UUID
    status: EnvironmentSessionLiveStatus
    started_at: datetime
    last_used_at: datetime
    # The environment's current timeouts, and when each would end the session
    # (``last_used_at`` + idle, ``started_at`` + lifetime). The runner's lease
    # stays the authority on liveness.
    idle_timeout_seconds: int
    max_lifetime_seconds: int
    idle_expires_at: datetime
    lifetime_expires_at: datetime
    # Whether the sandbox has background processes (its image declares daemons), so the list can
    # offer "Restart background processes".
    has_daemons: bool = False


class EnvironmentSessionStopResponse(BaseModel):
    """The session after a stop. ``stopped`` is True when this call ended it,
    False when it had already ended (stopping is idempotent: 200 either way);
    ``ended_reason`` then says why it ended."""

    id: UUID
    environment_id: UUID
    status: Literal["starting", "running", "ended"]
    ended_reason: str | None = None
    ended_at: datetime | None = None
    stopped: bool


# --- the sandbox View page and "Recently ended" ---------------------------------


class EnvironmentEndedSessionSummary(BaseModel):
    """One ended sandbox, for the "Recently ended" list. Like the live row:
    the owner by kind and id only, never content."""

    id: UUID
    environment: EnvironmentSessionEnvironment
    user: EnvironmentSessionUser
    owner_kind: EnvironmentSessionOwnerKind
    owner_id: UUID
    started_at: datetime
    last_used_at: datetime
    ended_at: datetime
    # An ``EnvironmentSessionEndReason`` value; NULL only for a row that
    # ended before the reason was recorded.
    ended_reason: str | None = None


class EnvironmentEndedSessionPage(BaseModel):
    """``GET /sessions/ended``: the sessions that ended within the last
    ``window_days`` days, newest first, one page (``total`` counts them all)."""

    items: list[EnvironmentEndedSessionSummary]
    total: int
    limit: int
    offset: int
    window_days: int


class EnvironmentSessionCall(BaseModel):
    """One tool call made in a session, from the audit rows: when, which tool,
    how long and whether it succeeded. No arguments and no result (they can
    carry employee data)."""

    at: datetime
    tool: str
    duration_ms: int
    # The audit step status (``success`` | ``error`` | a denial ...).
    status: str
    ok: bool


class EnvironmentSessionFileIn(BaseModel):
    """A file copied into the sandbox's ``/work/in``: its name and size only.
    ``via`` is how it got there: ``message`` (an attachment of the turn,
    copied automatically) or ``import_attachment`` (the model asked for it)."""

    at: datetime
    name: str
    size: int
    via: Literal["message", "import_attachment"]


class EnvironmentSessionFileOut(BaseModel):
    """A file delivered from ``/work/out`` with an answer: name and size only."""

    at: datetime
    name: str
    size: int


class SandboxResources(BaseModel):
    """One reading of a running sandbox. ``cpu_percent`` is the share of
    ``cpu_limit_cores`` in use. Memory counts the ``/work`` and ``/tmp`` files.
    The disk figures are the ``/work`` workspace only (None when it could
    not be read)."""

    cpu_percent: float
    cpu_limit_cores: float
    memory_used_bytes: int
    memory_limit_bytes: int
    disk_used_bytes: int | None = None
    disk_limit_bytes: int | None = None


class SandboxProcessRow(BaseModel):
    """A process by program name only (the executable's short name): never a
    command line or a path. ``cpu_percent`` is its CPU time over its life, as
    a percent of one CPU."""

    pid: int
    name: str
    running_seconds: float
    cpu_percent: float
    memory_bytes: int


SandboxLiveState = Literal["available", "starting", "gone", "unavailable", "not_configured"]


class SandboxSettings(BaseModel):
    """What a RUNNING sandbox really has, read from the runner (its lease and
    network): they can differ from the environment's current settings when the
    admin changed those after the sandbox started."""

    idle_timeout_seconds: int
    max_lifetime_seconds: int
    internet_access: bool


class EnvironmentSessionDaemon(BaseModel):
    """One background process of a running sandbox, as the runner reports it: its state, how often
    it was started (``generation``) and restarted, the exit code of its last run, and the end of
    its output (control characters removed; the runner keeps the last 64 KiB in memory only)."""

    name: str
    state: str
    generation: int | None = None
    restart_count: int
    last_exit_code: int | None = None
    log_tail: str


class EnvironmentSessionDaemonList(BaseModel):
    """``GET /sessions/{id}/daemons``: a running sandbox's daemons, read from its runner now."""

    id: UUID
    daemons: list[EnvironmentSessionDaemon]


class EnvironmentSessionDaemonsRestarted(BaseModel):
    """``POST /sessions/{id}/daemons/restart``: the sandbox's daemons were restarted (the sandbox
    and its /work stay)."""

    id: UUID
    daemons: list[EnvironmentSessionDaemon]


class EnvironmentSessionLive(BaseModel):
    """The live parts of a running sandbox's View page, read from the runner.
    ``state`` says why they may be missing: ``starting`` (no sandbox yet),
    ``gone`` (the runner no longer has it), ``unavailable`` (the runner could
    not be asked; ``message`` says why), ``not_configured``. ``available`` can
    still lack one of the two (``message`` then says which)."""

    state: SandboxLiveState
    message: str | None = None
    resources: SandboxResources | None = None
    processes: list[SandboxProcessRow] | None = None
    processes_truncated: bool = False
    # The background processes (daemons) of the sandbox; None when it has none or the runner
    # could not say.
    daemons: list[EnvironmentSessionDaemon] | None = None
    # The sandbox's own settings; None when the runner could not say (the
    # page then shows the environment's current settings, labelled as such).
    settings: SandboxSettings | None = None


class EnvironmentSessionDetail(BaseModel):
    """``GET /sessions/{id}``: one sandbox's View page, live or ended.

    ``definition_hash`` is the image the sandbox started from;
    ``on_older_version`` is True when the environment's image definition has
    changed since. ``internet_access`` and the two timeouts are the
    environment's CURRENT settings (a session does not record them; for a
    running one ``live.settings`` carries the sandbox's own, and the expiry
    times below use those when present); ``idle_expires_at`` /
    ``lifetime_expires_at`` are None once it ended.
    ``live`` is None for an ended session."""

    id: UUID
    environment: EnvironmentSessionEnvironment
    user: EnvironmentSessionUser
    owner_kind: EnvironmentSessionOwnerKind
    owner_id: UUID
    status: Literal["starting", "running", "ended"]
    started_at: datetime
    last_used_at: datetime
    ended_at: datetime | None = None
    ended_reason: str | None = None
    definition_hash: str
    current_definition_hash: str
    on_older_version: bool
    internet_access: bool
    idle_timeout_seconds: int
    max_lifetime_seconds: int
    idle_expires_at: datetime | None = None
    lifetime_expires_at: datetime | None = None
    activity: list[EnvironmentSessionCall]
    activity_truncated: bool = False
    files_in: list[EnvironmentSessionFileIn]
    files_in_truncated: bool = False
    files_out: list[EnvironmentSessionFileOut]
    files_out_truncated: bool = False
    live: EnvironmentSessionLive | None = None


# --- the helper library ------------------------------------------------------


class EnvironmentHelperOwner(BaseModel):
    id: UUID
    email: str
    display_name: str


class EnvironmentHelperPersona(BaseModel):
    id: UUID
    name: str


class EnvironmentHelperSummary(BaseModel):
    """One helper of an environment, as the admin's Helpers section lists it:
    owner, persona, name, one-line description, size and last use. No code
    (``EnvironmentHelperDetail`` has it)."""

    id: UUID
    user: EnvironmentHelperOwner
    persona: EnvironmentHelperPersona
    name: str
    description: str
    byte_size: int
    created_at: datetime
    updated_at: datetime
    last_used_at: datetime | None = None


class EnvironmentHelperDetail(EnvironmentHelperSummary):
    """A helper with its code (decrypted with the owner's key)."""

    content: str
