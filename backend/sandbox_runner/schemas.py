"""Wire models of the sandbox runner's API.

Shared by the runner (`app`) and the callers' `client`, so neither side
re-declares the other's shapes and the client never imports the runner's
server side (nor, through it, the Docker client library).

Every request model forbids extra fields: the API names sandboxes, commands
and files, and no field — present or smuggled in — can express a container
setting (`Privileged`, binds, devices, namespaces, ...). The runner decides
every one of those itself (`docker_backend.build_container_create_body`).
"""

from __future__ import annotations

import base64
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.constants import (
    DEFAULT_SANDBOX_CPUS,
    DEFAULT_SANDBOX_MEMORY_MIB,
    DEFAULT_SANDBOX_WORK_MIB,
    DEFAULT_SERVICE_CALL_NPROC,
    DEFAULT_SERVICE_DAEMON_MAX_PROCESSES,
    DEFAULT_SERVICE_DAEMON_MEMORY_MIB,
    DEFAULT_SERVICE_MEMORY_MIB,
    DEFAULT_SERVICE_STORAGE_MB,
    DEFINITION_SETTING_ENV_PREFIX,
    DEFINITION_SETTINGS_MAX,
    EGRESS_RULE_MAX_ENTRIES,
    ENVIRONMENT_ARGV_MAX_TOKENS,
    ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS,
    ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS,
    ENVIRONMENT_MAX_FILES,
    ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS,
    ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS,
    ENVIRONMENT_MAX_NPM_PACKAGES,
    ENVIRONMENT_MAX_PACKAGES,
    ENVIRONMENT_MAX_PIP_PACKAGES,
    ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS,
    HELPER_FILE_MAX_BYTES,
    HELPER_FILES_MAX_COUNT,
    HELPER_PATH_MAX_LENGTH,
    SANDBOX_CPUS_MAX,
    SANDBOX_CPUS_MIN,
    SANDBOX_MEMORY_MIB_MAX,
    SANDBOX_MEMORY_MIB_MIN,
    SANDBOX_RUNNER_EXEC_ENV_MAX,
    SANDBOX_RUNNER_EXEC_ENV_MAX_BYTES,
    SANDBOX_RUNNER_EXEC_STDIN_MAX_BYTES,
    SANDBOX_WORK_MIB_MAX,
    SANDBOX_WORK_MIB_MIN,
    SERVICE_CALL_NPROC_MAX,
    SERVICE_CALL_NPROC_MIN,
    SERVICE_CALL_TIMEOUT_MAX_SECONDS,
    SERVICE_DAEMON_ARGV_MAX_TOKENS,
    SERVICE_DAEMON_ARGV_TOKEN_MAX_CHARS,
    SERVICE_DAEMON_ENV_MAX,
    SERVICE_DAEMON_MAX_PROCESSES_MAX,
    SERVICE_DAEMON_MAX_PROCESSES_MIN,
    SERVICE_DAEMON_MEMORY_MIB_MAX,
    SERVICE_DAEMON_MEMORY_MIB_MIN,
    SERVICE_DAEMON_NAME_PATTERN,
    SERVICE_DAEMON_READY_TIMEOUT_DEFAULT_SECONDS,
    SERVICE_DAEMON_READY_TIMEOUT_MAX_SECONDS,
    SERVICE_DAEMON_READY_TIMEOUT_MIN_SECONDS,
    SERVICE_DAEMONS_MAX,
    SERVICE_MAX_CONCURRENT_CALLS_MAX,
    SERVICE_MAX_CONCURRENT_CALLS_MIN,
    SERVICE_MEMORY_MAX_MIB,
    SERVICE_MEMORY_MIN_MIB,
    SERVICE_SESSION_IDLE_MAX_SECONDS,
    SERVICE_SESSION_IDLE_MIN_SECONDS,
    SERVICE_SESSION_KEY_PATTERN,
    SERVICE_SESSION_MAX_LIFETIME_MAX_SECONDS,
    SERVICE_SESSION_MAX_LIFETIME_MIN_SECONDS,
    SERVICE_SESSION_META_KEY_MAX_CHARS,
    SERVICE_SESSION_META_MAX_ENTRIES,
    SERVICE_SESSION_META_VALUE_MAX_CHARS,
    SERVICE_STORAGE_MB_MAX,
    SERVICE_STORAGE_MB_MIN,
    STREAM_CALL_ID_PATTERN,
    STREAM_KINDS,
    STREAM_MAX_FPS_MAX,
    STREAM_MAX_FPS_MIN,
    STREAM_MAX_FRAME_BYTES_MAX,
    STREAM_MAX_FRAME_BYTES_MIN,
)
from backend.egress_proxy.sandbox_rules import (
    EgressRule,
    RuleError,
    allowlist_rule,
    public_web_rule,
)
from backend.environments.build_files import FileError, check_files
from backend.environments.helper_files import HelperFileError, check_helpers
from backend.environments.image import (
    IMAGE_REFERENCE_RE,
    PACKAGE_NAME_RE,
    SpecError,
    check_npm_specs,
    check_pip_specs,
    image_hash,
)

# Docker image repository names are lowercase; ids are UUIDs in practice.
_ID_PATTERN = r"^[a-z0-9][a-z0-9_.-]{0,127}$"
ID_PATTERN = _ID_PATTERN
_HASH_PATTERN = r"^[a-f0-9]{8,128}$"
_IMAGE_HASH_PATTERN = r"^[a-f0-9]{64}$"
_BASE_IMAGE_MAX_CHARS = 512
_ARGV_ITEM_MAX_CHARS = 32 * 1024
_PROTECTED_TAG = re.compile(r"collhive-env/[a-z0-9][a-z0-9_.-]{0,127}:[a-f0-9]{64}")


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GpuHolderReport(BaseModel):
    sandbox_id: str
    environment_id: str
    session_id: str


class GpuReport(BaseModel):
    """One GPU the runner offers: `id` is how a sandbox's `gpu_id` names it."""

    id: str
    vendor: Literal["nvidia", "amd", "intel"]
    model: str
    # None when the driver reports none (an Intel GPU: sysfs has no memory attribute).
    memory_mib: int | None = None
    # The NVIDIA index, for display (`id` is the UUID).
    index: str | None = None
    # None: free.
    held_by: GpuHolderReport | None = None


class HealthResponse(BaseModel):
    # `degraded` when the runner is up but cannot reach Docker, so no sandbox
    # can start (the compose healthcheck then reports it unhealthy).
    status: Literal["ok", "degraded"]
    docker: Literal["reachable", "unreachable"]
    # The runner's own `SANDBOX_RUNNER_ID`: the admin's list shows what the
    # address reports. None from a runner that predates it.
    runner_id: str | None = None
    # The Docker host's capacity (`docker info`'s NCPU and MemTotal), for the admin page's
    # warning that a runner's maximum exceeds it. None when Docker did
    # not say, or from a runner that predates it.
    host_cpus: int | None = None
    host_memory_mib: int | None = None
    # The GPUs this runner offers, each with the sandbox that holds it; empty for a
    # runner with `SANDBOX_RUNNER_GPUS=none` and from a runner that predates GPU sandboxes.
    gpus: list[GpuReport] = Field(default_factory=list)


class PublicWebEgress(_Request):
    """The environment rule — ports 80/443, public addresses."""

    kind: Literal["public_web"]

    def to_rule(self) -> EgressRule:
        return public_web_rule()


class AllowlistEgress(_Request):
    """Only the listed destinations. Entries are `host`,
    `*.host`, `host:port` or `ip:port` (`[addr]:port` for IPv6) — the grammar
    of `backend.egress_proxy.sandbox_rules`; a bad one is a 422."""

    kind: Literal["allowlist"]
    entries: list[str] = Field(min_length=1, max_length=EGRESS_RULE_MAX_ENTRIES)

    @model_validator(mode="after")
    def _entries_parse(self) -> AllowlistEgress:
        try:
            allowlist_rule(self.entries)
        except RuleError as exc:
            raise ValueError(str(exc)) from exc
        return self

    def to_rule(self) -> EgressRule:
        return allowlist_rule(self.entries)

    def to_environment_rule(self, report_key: str) -> EgressRule:
        """An ENVIRONMENT sandbox's rule: names only, public addresses only, refusals counted
        under *report_key* (the environment's id)."""
        return allowlist_rule(self.entries, public_only=True, report_key=report_key)


EgressRequest = Annotated[PublicWebEgress | AllowlistEgress, Field(discriminator="kind")]


class ServiceStorage(_Request):
    """A service's persistent data folder: the runner keeps one named volume for
    *service_id* (the SERVICE's id, never a version's, so every published version reuses the
    same data) and mounts it at `/data` of the service's sandbox. `size_mb` is the limit the
    runner will measure and lock over later; creating the volume does not enforce it."""

    service_id: str = Field(pattern=_ID_PATTERN)
    size_mb: int = Field(
        default=DEFAULT_SERVICE_STORAGE_MB, ge=SERVICE_STORAGE_MB_MIN, le=SERVICE_STORAGE_MB_MAX
    )
    # Mount the folder read-write even when it is over its limit (the sandbox of a
    # `forget_user` hook call: deleting data is how a full folder gets room again). The runner's
    # sweep locks it again as soon as it measures the folder over the limit.
    unlock: bool = False


class ServiceDaemonReady(_Request):
    """How the runner knows a daemon is up: exactly one of a local `port` or a `command`."""

    port: int | None = Field(default=None, ge=1, le=65535)
    command: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=SERVICE_DAEMON_ARGV_MAX_TOKENS,
    )
    timeout_seconds: int = Field(
        default=SERVICE_DAEMON_READY_TIMEOUT_DEFAULT_SECONDS,
        ge=SERVICE_DAEMON_READY_TIMEOUT_MIN_SECONDS,
        le=SERVICE_DAEMON_READY_TIMEOUT_MAX_SECONDS,
    )

    @model_validator(mode="after")
    def _exactly_one_check(self) -> ServiceDaemonReady:
        if (self.port is None) == (self.command is None):
            raise ValueError("ready needs exactly one of port or command")
        if self.command is not None and not _argv_ok(self.command):
            raise ValueError("ready.command tokens must be non-empty and bounded")
        return self


def _argv_ok(argv: list[str]) -> bool:
    return all(0 < len(token) <= SERVICE_DAEMON_ARGV_TOKEN_MAX_CHARS for token in argv)


def _check_setting_env(value: dict[str, str] | None) -> dict[str, str] | None:
    """The bounds of a ``COLLHIVE_SETTING_*`` environment a request carries (an exec's, or the
    one a workspace's daemons start with): at most ``SANDBOX_RUNNER_EXEC_ENV_MAX`` variables and
    ``SANDBOX_RUNNER_EXEC_ENV_MAX_BYTES`` bytes, no NUL. The message names the field, never a
    value."""
    if value is None:
        return value
    if not 0 < len(value) <= SANDBOX_RUNNER_EXEC_ENV_MAX:
        raise ValueError(f"env holds 1 to {SANDBOX_RUNNER_EXEC_ENV_MAX} variables")
    total = 0
    for name, text in value.items():
        if not name.startswith(DEFINITION_SETTING_ENV_PREFIX) or not name.isascii():
            raise ValueError(f"an env name must start with {DEFINITION_SETTING_ENV_PREFIX}")
        total += len(name) + len(text.encode())
        if "\0" in text:
            raise ValueError("an env value must not hold a NUL character")
    if total > SANDBOX_RUNNER_EXEC_ENV_MAX_BYTES:
        raise ValueError(f"env is larger than {SANDBOX_RUNNER_EXEC_ENV_MAX_BYTES} bytes")
    return value


class ServiceDaemon(_Request):
    """One daemon of a service: a long-running process kept up in the service's container. The
    runner's own copy of the backend's `ServiceDaemonDefinition` (the runner imports no backend
    schema). The runner starts and supervises it (`service_daemons`)."""

    name: str = Field(pattern=SERVICE_DAEMON_NAME_PATTERN)
    command: list[str] = Field(min_length=1, max_length=SERVICE_DAEMON_ARGV_MAX_TOKENS)
    ready: ServiceDaemonReady | None = None
    restart: Literal["on_failure", "never"] = "on_failure"
    memory_mib: int = Field(
        default=DEFAULT_SERVICE_DAEMON_MEMORY_MIB,
        ge=SERVICE_DAEMON_MEMORY_MIB_MIN,
        le=SERVICE_DAEMON_MEMORY_MIB_MAX,
    )
    max_processes: int = Field(
        default=DEFAULT_SERVICE_DAEMON_MAX_PROCESSES,
        ge=SERVICE_DAEMON_MAX_PROCESSES_MIN,
        le=SERVICE_DAEMON_MAX_PROCESSES_MAX,
    )
    # A workspace's daemon also gets one variable per setting its definition declares.
    env: dict[str, str] | None = Field(
        default=None, max_length=SERVICE_DAEMON_ENV_MAX + DEFINITION_SETTINGS_MAX
    )

    @field_validator("command")
    @classmethod
    def _command_tokens(cls, v: list[str]) -> list[str]:
        if not _argv_ok(v):
            raise ValueError("command tokens must be non-empty and bounded")
        return v


class ServiceSandbox(_Request):
    """The sandbox is a SERVICE's (calls run as per-call
    uids through `POST /sandboxes/{id}/calls`). *max_concurrent_calls* is the
    cap the runner enforces across every caller. With `internet_access` the
    request names its egress rule, an `allowlist` or `public_web`, never
    the environments' implicit default; without it the sandbox has no network at all."""

    max_concurrent_calls: int = Field(
        ge=SERVICE_MAX_CONCURRENT_CALLS_MIN, le=SERVICE_MAX_CONCURRENT_CALLS_MAX
    )
    # The container's memory limit; each call's share is computed from it.
    memory_mib: int = Field(
        default=DEFAULT_SERVICE_MEMORY_MIB, ge=SERVICE_MEMORY_MIN_MIB, le=SERVICE_MEMORY_MAX_MIB
    )
    # The process and thread limit of each call; the container's pids limit is
    # sized from it.
    call_nproc: int = Field(
        default=DEFAULT_SERVICE_CALL_NPROC, ge=SERVICE_CALL_NPROC_MIN, le=SERVICE_CALL_NPROC_MAX
    )
    # The container's CPUs; the runner applies it as `NanoCpus`. The
    # runner trusts CollHive's number and checks only the absolute bounds.
    cpus: int = Field(default=DEFAULT_SANDBOX_CPUS, ge=SANDBOX_CPUS_MIN, le=SANDBOX_CPUS_MAX)
    # The persistent data folder. Absent = no volume (what every service had before); CollHive
    # sends it only for a service that turned it on, so a runner that predates it still serves
    # the rest.
    storage: ServiceStorage | None = None
    # The service's daemons. Absent = none; CollHive sends it only for a service that declares
    # some, so a runner that predates it still serves the rest.
    daemons: list[ServiceDaemon] | None = Field(
        default=None, min_length=1, max_length=SERVICE_DAEMONS_MAX
    )

    # The service is of context API 3: with network access its calls and daemons also get the
    # egress proxy as HTTPS_PROXY. CollHive sends it only when true, so a runner that predates it
    # still serves the rest (and one that has it treats an absent field as false).
    proxy_env: bool = False

    @field_validator("daemons")
    @classmethod
    def _daemon_names_unique(cls, v: list[ServiceDaemon] | None) -> list[ServiceDaemon] | None:
        if v is not None and len({d.name for d in v}) != len(v):
            raise ValueError("daemon names must be unique")
        return v


class CreateSandboxRequest(_Request):
    environment_id: str = Field(pattern=_ID_PATTERN)
    definition_hash: str = Field(pattern=_HASH_PATTERN)
    session_id: str = Field(pattern=_ID_PATTERN)
    idle_ttl: int = Field(
        ge=ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS, le=ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS
    )
    max_lifetime: int = Field(
        ge=ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS, le=ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS
    )
    # The environment's "Internet access". True puts
    # the sandbox on its own internal network whose only way out is the
    # egress proxy (refused, 409 `egress_unavailable`, when there is no
    # proxy); false — and absent — keeps `NetworkMode: none`.
    internet_access: bool = False
    # The sandbox's egress rule. Absent with `internet_access`
    # means `public_web` (what every environment sandbox has always had);
    # only valid with `internet_access`.
    egress: EgressRequest | None = None
    # Set for a service's sandbox (its code is then pushed
    # with `PUT /sandboxes/{id}/files` and called through `.../calls`).
    service: ServiceSandbox | None = None
    # An ENVIRONMENT sandbox's size (a service's are in `service`). Absent
    # is today's 1 CPU, 2048 MiB and 1024 MiB of `/work`; the runner applies what it is told
    # (`NanoCpus`, `Memory`, the `/work` tmpfs) and checks only the absolute bounds.
    cpus: int = Field(default=DEFAULT_SANDBOX_CPUS, ge=SANDBOX_CPUS_MIN, le=SANDBOX_CPUS_MAX)
    memory_mib: int = Field(
        default=DEFAULT_SANDBOX_MEMORY_MIB, ge=SANDBOX_MEMORY_MIB_MIN, le=SANDBOX_MEMORY_MIB_MAX
    )
    work_mib: int = Field(
        default=DEFAULT_SANDBOX_WORK_MIB, ge=SANDBOX_WORK_MIB_MIN, le=SANDBOX_WORK_MIB_MAX
    )
    # The GPU an ENVIRONMENT sandbox asks for (`any`, or one vendor). The runner
    # picks one free GPU of that vendor, or refuses 409 `gpu_busy`; CollHive sends the field only
    # when it is not `none`, so a runner that predates GPU sandboxes still serves the rest.
    gpu: Literal["none", "any", "nvidia", "amd", "intel"] = "none"
    # An ENVIRONMENT sandbox's daemons (a service's are in `service`): started with the sandbox
    # as their own uids and supervised by the runner. Absent = none; CollHive sends the field
    # only for an environment that declares some, so a runner that predates it still serves the
    # rest. Their memory and processes are counted inside the sandbox's own limits.
    daemons: list[ServiceDaemon] | None = Field(
        default=None, min_length=1, max_length=SERVICE_DAEMONS_MAX
    )
    # What each daemon of an ENVIRONMENT sandbox reads on its stdin at every start (base64 of at
    # most ``SANDBOX_RUNNER_EXEC_STDIN_MAX_BYTES`` bytes): the workspace's secret settings,
    # ``{"collhive_stdin": 1, "secrets": {...}}``. Sent only when there are some; held in the
    # runner's memory only (never in a label, a file or the log), so a sandbox the runner adopts
    # after a restart starts its daemons without it.
    daemon_stdin: str | None = None
    # The ordinary settings of the workspace, ``COLLHIVE_SETTING_<NAME>`` variables added to every
    # daemon's start environment: held in the runner's memory like ``daemon_stdin`` (never in a
    # label, so they cannot overflow one), re-fed at each restart of a daemon, and absent after a
    # runner restart adopts the sandbox. Sent only when there are some.
    daemon_env: dict[str, str] | None = None

    @field_validator("daemon_env")
    @classmethod
    def _daemon_env_bounded(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        return _check_setting_env(value)

    @field_validator("daemon_stdin")
    @classmethod
    def _daemon_stdin_bounded(cls, value: str | None) -> str | None:
        if value is None:
            return value
        try:
            raw = base64.b64decode(value, validate=True)
        except (ValueError, TypeError):
            raise ValueError("daemon_stdin is not base64") from None
        if not 0 < len(raw) <= SANDBOX_RUNNER_EXEC_STDIN_MAX_BYTES:
            raise ValueError(f"daemon_stdin holds 1 to {SANDBOX_RUNNER_EXEC_STDIN_MAX_BYTES} bytes")
        return value

    @model_validator(mode="after")
    def _idle_within_lifetime(self) -> CreateSandboxRequest:
        if self.idle_ttl > self.max_lifetime:
            raise ValueError("idle_ttl must not exceed max_lifetime")
        if self.egress is not None and not self.internet_access:
            raise ValueError("egress needs internet_access")
        if self.service is None and isinstance(self.egress, AllowlistEgress):
            # A workspace reaches public sites only: refused here, whatever the caller sent.
            try:
                self.egress.to_environment_rule(self.environment_id)
            except RuleError as exc:
                raise ValueError(str(exc)) from exc
        if self.service is not None and self.gpu != "none":
            raise ValueError("a service sandbox gets no GPU")
        if (self.daemon_stdin is not None or self.daemon_env is not None) and (
            self.service is not None or not self.daemons
        ):
            raise ValueError("daemon_stdin and daemon_env go with a workspace's daemons")
        if self.daemons is not None:
            if self.service is not None:
                raise ValueError("a service's daemons are in `service`")
            if len({d.name for d in self.daemons}) != len(self.daemons):
                raise ValueError("daemon names must be unique")
        if self.service is not None and (
            self.cpus != DEFAULT_SANDBOX_CPUS
            or self.memory_mib != DEFAULT_SANDBOX_MEMORY_MIB
            or self.work_mib != DEFAULT_SANDBOX_WORK_MIB
        ):
            raise ValueError("a service sandbox takes its size from `service`")
        if self.service is not None and self.internet_access and self.egress is None:
            # A service names its rule (an allowlist or public_web); it never
            # takes the environment default.
            raise ValueError("a service sandbox with internet_access needs an egress rule")
        return self


class SandboxInfo(BaseModel):
    sandbox_id: str
    environment_id: str
    session_id: str
    definition_hash: str
    image: str
    running: bool
    created_at: float
    last_used_at: float
    # When the runner removes it unless it is used (min of idle and deadline),
    # and the absolute deadline (created_at + max_lifetime).
    expires_at: float
    deadline: float
    # On its own network with the egress proxy (egress).
    internet_access: bool = False
    # The sandbox's own lease settings, in seconds (the admin's
    # View page shows what the running sandbox really has). None from a runner
    # that predates the fields.
    idle_ttl: int | None = None
    max_lifetime: int | None = None
    # The GPU it holds (the id the runner reports); None without one, and from a
    # runner that predates GPU sandboxes.
    gpu_id: str | None = None


class SandboxList(BaseModel):
    sandboxes: list[SandboxInfo]


class StreamSpec(_Request):
    """A call that may stream a live view (`COLLHIVE_STREAM` is set for it). *call_id* names the
    call in `GET /sandboxes/{id}/calls/{call_id}/stream` and is unique among the sandbox's calls
    in flight. The limits are the call's own; the runner clamps them to its hard ceilings and
    drops what a call sends over them. A call with no spec has no channel at all."""

    call_id: str = Field(pattern=STREAM_CALL_ID_PATTERN)
    max_fps: int = Field(ge=STREAM_MAX_FPS_MIN, le=STREAM_MAX_FPS_MAX)
    max_frame_bytes: int = Field(ge=STREAM_MAX_FRAME_BYTES_MIN, le=STREAM_MAX_FRAME_BYTES_MAX)
    kinds: list[Literal["frame", "text"]] = Field(min_length=1, max_length=len(STREAM_KINDS))

    @field_validator("kinds")
    @classmethod
    def _unique_kinds(cls, kinds: list[str]) -> list[str]:
        if len(set(kinds)) != len(kinds):
            raise ValueError("the kinds are listed once each")
        return kinds


class StreamSummary(BaseModel):
    """What a call streamed, as the runner counted it. *channel*: ``ok``; ``unavailable``: the
    relay could not start (the sandbox's image or filesystem), so the call ran with no channel;
    ``broken``: the channel broke its format and was closed mid-call. *last_frame* is the newest
    valid JPEG (base64), kept even when the frame rate stopped it being sent to viewers,
    *last_text* the last status line; both None when nothing came."""

    channel: Literal["ok", "unavailable", "broken"] = "ok"
    frames_sent: int = 0
    frames_dropped: int = 0
    texts_sent: int = 0
    texts_dropped: int = 0
    bytes: int = 0
    duration_seconds: float = 0.0
    last_frame: str | None = None
    last_text: str | None = None


class ExecRequest(_Request):
    # An error names the field, never its input: ``stdin`` holds a typed secret.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    argv: list[str] = Field(min_length=1, max_length=ENVIRONMENT_ARGV_MAX_TOKENS)
    timeout: float = Field(gt=0, le=ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS)
    # An environment tool that may stream (sent only for one that does).
    stream: StreamSpec | None = None
    # A DECLARED tool's call: it fails, 409 `daemon_not_ready`, while a daemon of the sandbox is
    # `exhausted` or will not run again; `exec` and the file tools still run then, so the model
    # can look at what is wrong. Sent only when true.
    declared: bool = False
    # The caller's name for this command, so it can be stopped on purpose (`POST
    # /sandboxes/{id}/exec/{call_id}/cancel`). Sent only for a sandbox with daemons.
    call_id: str | None = Field(default=None, pattern=STREAM_CALL_ID_PATTERN)
    # What the command reads on its stdin (base64 of at most ``SANDBOX_RUNNER_EXEC_STDIN_MAX_BYTES``
    # bytes), set only for a declared tool that takes a secret the employee typed. Sent only when
    # present, so every other call is the request it always was (stdin at EOF); never logged, and
    # never put in argv, the environment or a file.
    stdin: str | None = None
    # Extra environment variables for this one command: a workspace's ordinary settings, each
    # ``COLLHIVE_SETTING_<NAME>``. Sent only when there are some; never logged (a setting's value
    # is the admin's, and an error names the field, never its input).
    env: dict[str, str] | None = None

    @field_validator("env")
    @classmethod
    def _env_bounded(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        return _check_setting_env(value)

    @field_validator("stdin")
    @classmethod
    def _stdin_bounded(cls, value: str | None) -> str | None:
        if value is None:
            return value
        try:
            raw = base64.b64decode(value, validate=True)
        except (ValueError, TypeError):
            raise ValueError("stdin is not base64") from None
        if not 0 < len(raw) <= SANDBOX_RUNNER_EXEC_STDIN_MAX_BYTES:
            raise ValueError(
                f"stdin holds 1 to {SANDBOX_RUNNER_EXEC_STDIN_MAX_BYTES} bytes, not {len(raw)}"
            )
        return value

    @model_validator(mode="after")
    def _items_bounded(self) -> ExecRequest:
        if any(len(item) > _ARGV_ITEM_MAX_CHARS for item in self.argv):
            raise ValueError(f"an argv item is longer than {_ARGV_ITEM_MAX_CHARS} characters")
        if not self.argv[0] or self.argv[0].startswith("-"):
            raise ValueError("argv[0] is the program: it must be non-empty and not start with '-'")
        return self


class ExecCancelResponse(BaseModel):
    # stopped: the command was still running (or waiting for the daemons) and was stopped.
    # daemons_restarted: the sandbox's daemons were restarted because of it.
    stopped: bool
    daemons_restarted: bool


class ExecResponse(BaseModel):
    # completed: the command exited (any exit code); timeout / output_limit:
    # the runner stopped it, and stdout/stderr hold what it wrote until then;
    # sandbox_destroyed: it was stopped but could not be cleaned up, so the
    # whole sandbox was destroyed (the next call on it answers "sandbox gone").
    outcome: Literal["completed", "timeout", "output_limit", "sandbox_destroyed"]
    exit_code: int | None
    stdout: str
    stderr: str
    # What the command streamed; None for one that had no stream spec.
    stream: StreamSummary | None = None
    # The names of the daemons that were restarted since the last call that was told (a
    # force-stop, a crash, an admin's restart, a runner restart): the result then starts with a
    # note. None for a sandbox without daemons, or when nothing was restarted.
    daemons_restarted: list[str] | None = None


class SessionSpec(_Request):
    """Run the call in a kept-open process instead of a fresh one.

    *key* is opaque to the runner (the backend hashes what must never be shared: the
    employee, the credential, the revision, the settings): the same key reaches the same
    process, any other key never does. Requests of one key run one at a time. The process
    ends on *idle_seconds* without a request, *max_lifetime_seconds* after its start, a call
    timeout, its own exit, an explicit end, or its container's end. *meta* is a few opaque
    labels the runner lists back (never a credential)."""

    key: str = Field(pattern=SERVICE_SESSION_KEY_PATTERN)
    idle_seconds: int = Field(
        ge=SERVICE_SESSION_IDLE_MIN_SECONDS, le=SERVICE_SESSION_IDLE_MAX_SECONDS
    )
    max_lifetime_seconds: int = Field(
        ge=SERVICE_SESSION_MAX_LIFETIME_MIN_SECONDS, le=SERVICE_SESSION_MAX_LIFETIME_MAX_SECONDS
    )
    meta: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check(self) -> SessionSpec:
        if self.idle_seconds > self.max_lifetime_seconds:
            raise ValueError("a session's idle window cannot exceed its lifetime")
        if len(self.meta) > SERVICE_SESSION_META_MAX_ENTRIES or any(
            not 0 < len(k) <= SERVICE_SESSION_META_KEY_MAX_CHARS
            or len(v) > SERVICE_SESSION_META_VALUE_MAX_CHARS
            for k, v in self.meta.items()
        ):
            raise ValueError("a session's labels are a few short texts")
        return self


class CallRequest(_Request):
    """`POST /sandboxes/{id}/calls`. *payload* is the one
    JSON document the shim reads on stdin (it carries the employee's
    credential: it is never logged, never put in argv or a file). The runner
    builds the command itself from *runtime*. With *session* the document is
    one request line to a kept-open process instead of the stdin of a fresh one."""

    payload: dict[str, Any]
    timeout_seconds: float = Field(gt=0, le=SERVICE_CALL_TIMEOUT_MAX_SECONDS)
    runtime: Literal["python", "node", "stdio_mcp"]
    session: SessionSpec | None = None
    # Daemons the call does not wait for (CollHive gave up on them: they are `failed` for the
    # service). Sent only when there are some.
    skip_daemons: list[str] | None = Field(default=None, max_length=SERVICE_DAEMONS_MAX)
    # A call that may stream a live view; absent = no channel. Never for a stdio MCP server.
    stream: StreamSpec | None = None

    @model_validator(mode="after")
    def _stream_needs_code_runtime(self) -> CallRequest:
        if self.stream is not None and self.runtime == "stdio_mcp":
            raise ValueError("a stdio MCP server cannot stream")
        return self


DaemonStateName = Literal["starting", "ready", "restarting", "exhausted", "stopped"]


class DaemonBrief(BaseModel):
    name: str
    state: DaemonStateName
    # How many times this daemon was started (1 for its first start).
    generation: int | None = None


class DaemonInfo(DaemonBrief):
    """One daemon, as `GET /sandboxes/{id}/daemons` reports it: its state, how often the runner
    restarted it, the exit code of its last run, and the tail of its combined stdout and stderr
    (the last `SERVICE_DAEMON_LOG_BUFFER_BYTES`, restarts marked; in memory only)."""

    restart_count: int
    last_exit_code: int | None = None
    log_tail: str


class DaemonList(BaseModel):
    daemons: list[DaemonInfo]


class CallResponse(BaseModel):
    # completed: the call exited (any exit code) and *stdout* is the shim's
    # result document; timeout / output_limit: the runner stopped it (what it
    # wrote until then is in stdout / stderr); sandbox_destroyed: the sandbox
    # was lost or destroyed during the call (it may have partly run).
    outcome: Literal["completed", "timeout", "output_limit", "sandbox_destroyed"]
    exit_code: int | None
    stdout: str
    # The tail of stderr, bounded; for an admin's diagnosis only.
    stderr: str
    duration_seconds: float
    # A session call: whether it reused a process that was already running
    # (False: it started one), and whether the session ended with this call. None
    # for a call that asked for no session.
    session_reused: bool | None = None
    session_ended: bool | None = None
    # The sandbox's daemons and their state when the call ended; None for a sandbox without
    # daemons. CollHive replaces a container whose daemon is `exhausted`.
    daemons: list[DaemonBrief] | None = None
    # What the call streamed; None for a call that had no stream spec.
    stream: StreamSummary | None = None


class SessionInfo(BaseModel):
    """One kept-open process, as the admin's view lists it: never a credential, never the
    key's inputs - the caller's own *meta* labels and the times."""

    key: str
    meta: dict[str, str]
    started_at: float
    last_used_at: float
    busy: bool
    requests: int


class SessionList(BaseModel):
    sessions: list[SessionInfo]


class SessionEnded(BaseModel):
    ended: int


class HeartbeatResponse(BaseModel):
    sandbox_id: str
    expires_at: float
    deadline: float


class RemovedResponse(BaseModel):
    removed: bool


class BuildFile(_Request):
    """One pinned build-time file. The rules are ``build_files.check_files``'s,
    applied by ``BuildImageRequest``; the build script applies them once more."""

    url: str = Field(max_length=4096)
    sha256: str = Field(max_length=128)
    path: str = Field(max_length=4096)
    unpack: bool = False
    strip_components: int = 0


class BuildHelper(_Request):
    """One helper file of a workspace (``backend/environments/helper_files.py``). The rules are
    re-checked by ``BuildImageRequest``; the runner trusts nothing from its caller."""

    path: str = Field(max_length=HELPER_PATH_MAX_LENGTH)
    content: str = Field(max_length=HELPER_FILE_MAX_BYTES)
    executable: bool = False


class BuildImageRequest(_Request):
    """`POST /images/build`: an environment's image, by its
    definition. Every value is re-checked here — the runner never trusts
    its caller with what reaches a Dockerfile — and `image_hash` must be
    the hash of exactly this definition (base image, apt packages and the Python / Node.js switches,
    the pip / npm lists and the
    install-scripts switch), so the tag (`collhive-env/<environment_id>:
    <image_hash>`) always names what was built."""

    environment_id: str = Field(pattern=_ID_PATTERN)
    image_hash: str = Field(pattern=_IMAGE_HASH_PATTERN)
    base_image: str = Field(min_length=1, max_length=_BASE_IMAGE_MAX_CHARS)
    packages: list[str] = Field(max_length=ENVIRONMENT_MAX_PACKAGES)
    python_enabled: bool = False
    node_enabled: bool = False
    pip_packages: list[str] = Field(default=[], max_length=ENVIRONMENT_MAX_PIP_PACKAGES)
    npm_packages: list[str] = Field(default=[], max_length=ENVIRONMENT_MAX_NPM_PACKAGES)
    allow_install_scripts: bool = False
    # Set (the shim's version) for a SERVICE image, which adds the
    # service prerequisites and the shim, and joins the hash. A service has
    # exactly one runtime, so exactly one of the two boxes.
    service_runtime_version: int | None = Field(default=None, ge=1)
    # Set for a STDIO MCP service's image (the bin the one pinned package
    # must provide). It is a service image whose Python is always on (CollHive's bridge) and
    # whose Node is on for an npm package only, and it joins the hash.
    mcp_program: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}$")
    # Pinned build-time files. Re-checked here (the runner trusts nothing from its
    # caller), part of the hash, and never on a stdio MCP service image.
    files: list[BuildFile] = Field(default=[], max_length=ENVIRONMENT_MAX_FILES)
    # A workspace's helper files (never on a service image). Re-checked here, part of the hash.
    helpers: list[BuildHelper] = Field(default=[], max_length=HELPER_FILES_MAX_COUNT)
    # A workspace's daemons (never on a service image): nothing of them reaches the Dockerfile,
    # but they are part of the hash, so the runner checks the hash against them too.
    daemons: list[ServiceDaemon] = Field(default=[], max_length=SERVICE_DAEMONS_MAX)
    # A workspace's settings declaration (never on a service image): nothing of it reaches the
    # Dockerfile, but it is part of the hash, so the runner checks the hash against it too.
    settings: list[dict[str, Any]] = Field(default=[], max_length=DEFINITION_SETTINGS_MAX)

    @model_validator(mode="after")
    def _definition_valid(self) -> BuildImageRequest:
        if self.mcp_program is not None:
            if self.service_runtime_version is None:
                raise ValueError("an MCP program belongs to a service image")
            if not self.python_enabled:
                raise ValueError("a stdio MCP service image has Python")
            if len(self.pip_packages) + len(self.npm_packages) != 1:
                raise ValueError("a stdio MCP service installs exactly one package")
            if bool(self.npm_packages) != self.node_enabled:
                raise ValueError("Node.js is enabled exactly for an npm package")
        elif self.service_runtime_version is not None and self.python_enabled == self.node_enabled:
            raise ValueError("a service image has exactly one runtime: Python or Node.js")
        if not IMAGE_REFERENCE_RE.fullmatch(self.base_image):
            raise ValueError(f"{self.base_image!r} is not a container image reference")
        for package in self.packages:
            if not PACKAGE_NAME_RE.fullmatch(package):
                raise ValueError(f"{package!r} is not a Debian package name")
        if len(set(self.packages)) != len(self.packages):
            raise ValueError("a package is listed twice")
        if self.pip_packages and not self.python_enabled:
            raise ValueError("pip packages need Python to be enabled")
        if self.npm_packages and not self.node_enabled:
            raise ValueError("npm packages need Node.js to be enabled")
        try:
            check_pip_specs(self.pip_packages)
            check_npm_specs(self.npm_packages)
        except SpecError as exc:
            raise ValueError(str(exc)) from exc
        if self.files and self.mcp_program is not None:
            raise ValueError("a stdio MCP service image has no build-time files")
        try:
            check_files([f.model_dump() for f in self.files], max_files=ENVIRONMENT_MAX_FILES)
        except FileError as exc:
            raise ValueError(f"files[{exc.index}]: {exc}") from exc
        if self.helpers and self.service_runtime_version is not None:
            raise ValueError("a service image has no helper files")
        try:
            check_helpers([h.model_dump() for h in self.helpers])
        except HelperFileError as exc:
            raise ValueError(str(exc)) from exc
        if self.daemons and self.service_runtime_version is not None:
            raise ValueError("a service image has no daemons (they are its revision's)")
        if self.settings and self.service_runtime_version is not None:
            raise ValueError("a service image has no settings (they are its revision's)")
        expected = image_hash(
            self.base_image,
            self.packages,
            python_enabled=self.python_enabled,
            node_enabled=self.node_enabled,
            pip_packages=self.pip_packages,
            npm_packages=self.npm_packages,
            allow_install_scripts=self.allow_install_scripts,
            service_runtime_version=self.service_runtime_version,
            mcp_program=self.mcp_program,
            files=[f.model_dump() for f in self.files],
            helpers=[h.model_dump() for h in self.helpers],
            daemons=[d.model_dump(mode="json", exclude_none=True) for d in self.daemons],
            settings=self.settings or None,
        )
        if expected != self.image_hash:
            raise ValueError("image_hash is not the hash of this definition")
        return self


class BuildImageResponse(BaseModel):
    # succeeded: the image is tagged and ready; failed: nothing usable was
    # tagged (the pull, a build step, a refused base image or the timeout),
    # `error` says which. `log_tail` is the end of the build log, bounded.
    outcome: Literal["succeeded", "failed"]
    image: str
    image_id: str | None = None
    log_tail: str
    error: str | None = None
    # The versions a succeeded build installed, as
    # `InstalledPackages.to_json()`: {"pip": [[name, version], ...], "npm": ..., and for a stdio
    # MCP service's image "mcp_bin": "/opt/collhive/mcp/bin/<program>"}.
    installed: dict[str, Any] = {}


class ProtectedImagesRequest(_Request):
    """`PUT /images/protected`: the `collhive-env/...`
    tags the unused-image prune must keep - an environment's fallback image
    while its newest build failed or is running. Replaces the whole set; the
    orchestrator sends it on every image reconcile. In memory on the runner."""

    tags: list[str] = Field(max_length=10_000)

    @model_validator(mode="after")
    def _tags_valid(self) -> ProtectedImagesRequest:
        for tag in self.tags:
            if not _PROTECTED_TAG.fullmatch(tag):
                raise ValueError(f"{tag!r} is not a collhive-env image tag")
        return self


class ImageList(BaseModel):
    """`GET /images`: every `collhive-env/...` tag on the Docker host."""

    images: list[str]


class ServiceDataRemoved(BaseModel):
    """`DELETE /service-data/{service_id}`: whether the service's data volume existed and is
    now gone. A service with no volume on this runner is `removed: false`, never an error."""

    removed: bool


class ServiceDataVolume(BaseModel):
    """One of this runner's service-data volumes, as `GET /service-data` reports it.
    *used_bytes* is None until the runner has measured it (a fresh runner start, a failed
    measurement); *limit_mb* is the limit its sandbox was created with (None when the runner has
    not seen one since it started); *locked* whether its folder is read-only for calls (or, with
    no sandbox, whether the last measurement was over the last known limit)."""

    service_id: str
    used_bytes: int | None = None
    limit_mb: int | None = None
    locked: bool = False
    measured_at: float | None = None
    # A running sandbox mounts it, so `limit_mb` and `locked` are that sandbox's own; false (or
    # absent, from an older runner) they are the last remembered limit's, which the backend
    # judges again against the service's current size.
    mounted: bool = False


class EgressRefusal(BaseModel):
    count: int = Field(ge=0)
    first_seen: int
    last_seen: int


class EgressRefusals(BaseModel):
    """`GET /egress/refusals`: the egress proxy's report of the host names a rule with a report
    key refused, as the proxy wrote it (the runner does not interpret it): `{report_key: {host:
    {count, first_seen, last_seen}}}`, Unix seconds. Empty when the proxy has written none."""

    version: int = 1
    refusals: dict[str, dict[str, EgressRefusal]] = Field(default_factory=dict)


class ServiceDataList(BaseModel):
    """`GET /service-data`: every service-data volume of this runner."""

    volumes: list[ServiceDataVolume]


class EnvironmentImagesRemoved(BaseModel):
    """`DELETE /environments/{environment_id}/images`: how many
    of the environment's images are gone from the host (an image another
    name or a child image still holds loses only the environment's tags and
    is not counted), and how many were left because a container still uses
    them (the unused-image prune removes those once nothing does). Nothing
    to remove is `0, 0`."""

    removed: int
    in_use: int


#: `POST /sandboxes`'s 404 body when the environment's image is not on the
#: Docker host: `{"detail": {"code": "image_missing", "message": ...}}`. The
#: code — not the bare 404, which a wrong URL or an older runner also
#: answers — is what tells a caller to rebuild.
IMAGE_MISSING_CODE = "image_missing"


#: `POST /sandboxes`'s 409 codes for an internet-enabled sandbox: no usable egress proxy
#: (none configured, missing, stopped or unlabelled), or no free subnet left in the per-sandbox
#: network pool. The
#: body is `{"detail": {"code": ..., "message": ...}}`.
EGRESS_UNAVAILABLE_CODE = "egress_unavailable"
NETWORK_POOL_EXHAUSTED_CODE = "network_pool_exhausted"

#: `POST /sandboxes`'s 409 codes for a GPU sandbox: every matching GPU is held by a
#: running sandbox (`gpu_busy`: try again when a session ends), or the runner offers none of the
#: kind, or runs under a runtime that cannot hand one out (`gpu_unavailable`). The body is
#: `{"detail": {"code": ..., "message": ...}}`.
GPU_BUSY_CODE = "gpu_busy"
GPU_UNAVAILABLE_CODE = "gpu_unavailable"


#: `POST /sandboxes/{id}/calls`'s 409 body when the sandbox already runs its
#: `max_concurrent_calls` (or no call uid is free): `{"detail": {"code":
#: "busy", "message": ...}}`. The caller waits and retries.
BUSY_CODE = "busy"
#: `POST /sandboxes/{id}/calls`'s 409 body when a daemon of the service is not ready in time (or
#: is `exhausted`): `{"detail": {"code": "daemon_not_ready", "message": ..., "daemon": name,
#: "state": ..., "log_tail": ..., "daemons": [{"name", "state"}]}}`. Nothing ran.
DAEMON_NOT_READY_CODE = "daemon_not_ready"
# A sandbox create the runner refuses: it has no free uid left for the daemons.
DAEMON_UIDS_EXHAUSTED_CODE = "daemon_uids_exhausted"
# A session call that waited its timeout for the same key's previous request.
SESSION_BUSY_CODE = "session_busy"


class ImageMissingDetail(BaseModel):
    code: Literal["image_missing"] = IMAGE_MISSING_CODE
    message: str


class FileListEntry(BaseModel):
    """One regular file in a listed directory. *name* is the base name."""

    name: str
    size: int = Field(ge=0)
    # Seconds since the epoch; 0 when the sandbox's `date` cannot say.
    mtime: int = Field(ge=0)


class FileListResponse(BaseModel):
    """`GET /sandboxes/{id}/files/list`: the regular files directly in one
    directory (no subdirectories, no symlinks), at most
    `SANDBOX_FILE_LIST_MAX_ENTRIES`, `truncated` when there were more."""

    path: str
    entries: list[FileListEntry]
    truncated: bool = False


class SandboxStats(BaseModel):
    """`GET /sandboxes/{id}/stats`: one Docker stats sample.

    *cpu_percent* is the share of the sandbox's CPU limit used between the
    two samples Docker takes (100 = the whole limit, *cpu_limit_cores* of
    CPU). *memory_used_bytes* is the cgroup's usage minus reclaimable page
    cache, *memory_limit_bytes* its limit; the `/work` and `/tmp` tmpfs files
    count in it. *disk_used_bytes* / *disk_limit_bytes* are the `/work`
    tmpfs's used and total size as `df` inside the sandbox reports them
    (`None` when `df` could not be read): the workspace only, not `/tmp`.
    """

    cpu_percent: float = Field(ge=0)
    cpu_limit_cores: float = Field(gt=0)
    memory_used_bytes: int = Field(ge=0)
    memory_limit_bytes: int = Field(ge=0)
    disk_used_bytes: int | None = Field(default=None, ge=0)
    disk_limit_bytes: int | None = Field(default=None, ge=0)


class ProcessInfo(BaseModel):
    """One process in a sandbox. *name* is the kernel's short program name
    (`comm`: the executable's base name, at most 15 characters). There is no
    field for a command line or a path, and none is ever read."""

    pid: int = Field(ge=1)
    name: str
    # Seconds since the process started.
    running_seconds: float = Field(ge=0)
    # Its CPU time over its lifetime, as a percent of one CPU.
    cpu_percent: float = Field(ge=0)
    # Resident memory.
    memory_bytes: int = Field(ge=0)


class ProcessList(BaseModel):
    """`GET /sandboxes/{id}/processes`: at most
    `SANDBOX_PROCESS_LIST_MAX_ENTRIES`, oldest first, `truncated` when there
    were more. The runner's own inspection process is not listed."""

    processes: list[ProcessInfo]
    truncated: bool = False
