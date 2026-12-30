"""What the runner's API does with sandboxes.

`SandboxService` sits between the HTTP routes (`app`) and Docker
(`docker_backend`): it creates hardened sandboxes from an identity and a
lease, runs commands and file operations in them through
`DockerWorkspaceBackend`, renews their lease on every use, and sweeps —
at startup and every `SANDBOX_LEASE_SWEEP_INTERVAL_SECONDS` — every
CollHive sandbox whose lease expired or that is past its max lifetime,
whatever the heartbeats say, plus `collhive-env` images nothing has used for
`ENVIRONMENT_IMAGE_PRUNE_AFTER_DAYS`.

A sandbox that is gone (removed, swept, stopped, never CollHive's, or past
its lease) is always `SandboxGoneError` — the API's "sandbox gone" (410).
No database: the lease lives on the container's labels and in this
process's memory (`lease.LeaseBook`).

An internet-enabled sandbox (`internet_access`) gets
its own internal network with the egress proxy (`egress.SandboxNetworks`);
every path that removes the sandbox removes that network too, and the
sweep removes orphaned ones. Without a usable proxy such a start is
refused (409 `egress_unavailable`), never given an open network.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import logging
import posixpath
import re
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from ipaddress import IPv4Network
from typing import Any

from pydantic_ai.workspaces import (
    Workspace,
    WorkspaceError,
    WorkspaceOutputLimitError,
    WorkspaceRef,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)

from backend.constants import (
    DEFAULT_EGRESS_PROXY_BIND,
    DEFAULT_ENVIRONMENT_SANDBOX_NETWORK_POOL,
    DEFAULT_SANDBOX_RUNNER_ID,
    DEFAULT_SERVICE_CALL_NPROC,
    DEFAULT_SERVICE_MEMORY_MIB,
    EGRESS_PROXY_ALIAS,
    ENVIRONMENT_BUILD_FILES_STAGE_MAX_AGE_SECONDS,
    ENVIRONMENT_CONTAINER_MEMORY_BYTES,
    ENVIRONMENT_CONTAINER_NANO_CPUS,
    ENVIRONMENT_DAEMONS_ENV,
    ENVIRONMENT_FILE_MAX_BYTES,
    ENVIRONMENT_FILE_OP_TIMEOUT_SECONDS,
    ENVIRONMENT_IMAGE_PRUNE_AFTER_DAYS,
    ENVIRONMENT_IMAGE_REPOSITORY,
    ENVIRONMENT_LABEL_CREATED_AT,
    ENVIRONMENT_LABEL_DAEMON_PREFIX,
    ENVIRONMENT_LABEL_DAEMON_STDIN,
    ENVIRONMENT_LABEL_DAEMON_UIDS,
    ENVIRONMENT_LABEL_DAEMONS,
    ENVIRONMENT_LABEL_DEFINITION_HASH,
    ENVIRONMENT_LABEL_ENVIRONMENT_ID,
    ENVIRONMENT_LABEL_FILES_STAGE,
    ENVIRONMENT_LABEL_GPU,
    ENVIRONMENT_LABEL_GPU_PROBE,
    ENVIRONMENT_LABEL_MANAGED,
    ENVIRONMENT_LABEL_RUNNER_ID,
    ENVIRONMENT_LABEL_SANDBOX_NETWORK,
    ENVIRONMENT_LABEL_SERVICE_CALL_NPROC,
    ENVIRONMENT_LABEL_SERVICE_DAEMONS,
    ENVIRONMENT_LABEL_SERVICE_MAX_CALLS,
    ENVIRONMENT_LABEL_SERVICE_MEMORY_MIB,
    ENVIRONMENT_LABEL_SESSION_ID,
    GPU_PROBE_IMAGE_PULL_SECONDS,
    GPU_PROBE_OUTPUT_MAX_BYTES,
    GPU_PROBE_TIMEOUT_SECONDS,
    GPU_VENDOR_LABELS,
    SANDBOX_CREATE_GRACE_SECONDS,
    SANDBOX_FILE_LIST_MAX_ENTRIES,
    SANDBOX_PROCESS_LIST_MAX_ENTRIES,
    SANDBOX_RUNNER_EXEC_CANCEL_WAIT_SECONDS,
    SANDBOX_RUNNER_EXEC_STOP_MEMORY_SECONDS,
    SANDBOX_RUNNER_FOREIGN_WARN_INTERVAL_SECONDS,
    SANDBOX_STATS_TIMEOUT_SECONDS,
    SERVICE_CALL_CLEANUP_FAILURES_MAX,
    SERVICE_CALL_OUTPUT_MAX_BYTES,
    SERVICE_CALL_STDERR_MAX_BYTES,
    SERVICE_DAEMON_ERROR_LOG_TAIL_CHARS,
    SERVICE_DAEMON_READY_TIMEOUT_MAX_SECONDS,
    SERVICE_DAEMON_UID_MAX,
    SERVICE_DAEMON_UID_MIN,
    SERVICE_DATA_LABEL_SERVICE_ID,
    SERVICE_PROXYCHAINS_CONF_PATH,
    SERVICE_RUN_COMMANDS,
    SERVICE_SESSION_COMMANDS,
    WORKSPACE_DAEMON_ADOPTED_GENERATION_BASE,
    WORKSPACE_DAEMON_FILE_WAIT_SECONDS,
    EnvironmentGpu,
    service_call_memory_bytes,
    service_max_concurrent_calls_allowed,
)
from backend.egress_proxy.sandbox_rules import EgressRule
from backend.environments.image import image_tag
from backend.sandbox_runner.config import EgressSettings, GpuSetting, runner_owns
from backend.sandbox_runner.docker_backend import (
    PROVIDER,
    ContainerSpec,
    DockerError,
    DockerHandle,
    DockerUnavailableError,
    DockerWorkspaceBackend,
    SandboxDestroyedError,
    SandboxEgress,
    SandboxImageMissingError,
    StdinHalfCloseUnsupportedError,
    WorkspaceFileTooLargeError,
    container_data,
)
from backend.sandbox_runner.egress import (
    EgressUnavailableError,
    SandboxNetworkPoolExhaustedError,
    SandboxNetworks,
    read_refusal_report,
)
from backend.sandbox_runner.gpus import (
    GpuCheckError,
    GpuDevice,
    GpuHolder,
    ProbeFailedError,
    ProbeResult,
    ProbeRunner,
    check_gpus,
    holders_from_containers,
    pick_free_gpu,
    vendors_for,
)
from backend.sandbox_runner.images import build_image
from backend.sandbox_runner.lease import Clock, Lease, LeaseBook, lease_from_labels
from backend.sandbox_runner.process_sessions import SessionManager
from backend.sandbox_runner.schemas import (
    BUSY_CODE,
    DAEMON_NOT_READY_CODE,
    DAEMON_UIDS_EXHAUSTED_CODE,
    EGRESS_UNAVAILABLE_CODE,
    GPU_BUSY_CODE,
    GPU_UNAVAILABLE_CODE,
    NETWORK_POOL_EXHAUSTED_CODE,
    AllowlistEgress,
    BuildImageRequest,
    BuildImageResponse,
    CallRequest,
    CallResponse,
    CreateSandboxRequest,
    DaemonBrief,
    DaemonInfo,
    DaemonList,
    EnvironmentImagesRemoved,
    ExecCancelResponse,
    ExecResponse,
    FileListEntry,
    FileListResponse,
    GpuHolderReport,
    GpuReport,
    HeartbeatResponse,
    ImageMissingDetail,
    ProcessInfo,
    ProcessList,
    SandboxInfo,
    SandboxStats,
    ServiceDaemon,
    ServiceDataList,
    ServiceDataRemoved,
    SessionList,
    StreamSpec,
    StreamSummary,
)
from backend.sandbox_runner.service_calls import (
    CallUidPool,
    ServiceCallBook,
    build_call_argv,
    proxy_env_of,
    proxychains_conf,
)
from backend.sandbox_runner.service_daemons import (
    DaemonManager,
    DaemonNotReadyError,
    DaemonTiming,
    DaemonUidsExhaustedError,
)
from backend.sandbox_runner.service_data import (
    ServiceDataError,
    ServiceDataUsage,
    check_data_folder_engine,
    data_limit_mb,
    data_readonly_mounted,
    data_unlocked,
    ensure_service_data_volume,
    has_service_data,
    list_service_data,
    over_limit,
    remove_service_data,
)
from backend.sandbox_runner.stream_hub import (
    CallStream,
    StreamHub,
    StreamPump,
    payload_stream,
    stream_directory,
    stream_env,
)

logger = logging.getLogger(__name__)

_MANAGED_FILTER = json.dumps({"label": [f"{ENVIRONMENT_LABEL_MANAGED}=true"]})
# The service-data volumes (and the sandboxes that mount one) carry the service's id label.
_MANAGED_FILTER_DATA = json.dumps(
    {"label": [f"{ENVIRONMENT_LABEL_MANAGED}=true", SERVICE_DATA_LABEL_SERVICE_ID]}
)
_IMAGE_TAG = re.compile(
    rf"^{re.escape(ENVIRONMENT_IMAGE_REPOSITORY)}/[a-z0-9][a-z0-9_.-]*:[A-Za-z0-9_.-]+$"
)
_DAY_SECONDS = 86400


class SandboxGoneError(Exception):
    """The sandbox does not exist (any more) as a live CollHive sandbox."""

    def __init__(self, sandbox_id: str) -> None:
        super().__init__(f"sandbox gone: {sandbox_id}")
        self.sandbox_id = sandbox_id


class SandboxRequestError(Exception):
    """The request cannot be served as asked; `status` is the HTTP answer."""

    def __init__(self, status: int, detail: str | dict) -> None:
        super().__init__(detail if isinstance(detail, str) else detail.get("message", ""))
        self.status = status
        self.detail = detail


def sandbox_image_tag(environment_id: str, definition_hash: str) -> str:
    """The image a sandbox of this definition starts from: the environment's
    image (`POST /images/build`), whose hash the caller passes as the
    sandbox's `definition_hash`."""
    return image_tag(environment_id, definition_hash)


def stdin_values(stdin: bytes | None) -> list[str]:
    """The secret values on a call's *stdin* (``{"collhive_stdin": 1, "inputs": {name: {value,
    origin}}, "secrets": {name: value}}``), for the live view's text lines to be scrubbed of.
    Never raises."""
    if not stdin:
        return []
    try:
        document = json.loads(stdin)
        inputs = document.get("inputs", {})
        found = [
            i["value"] for i in inputs.values() if isinstance(i.get("value"), str) and i["value"]
        ]
        found.extend(
            v for v in (document.get("secrets") or {}).values() if isinstance(v, str) and v
        )
        return found
    except (ValueError, AttributeError, TypeError, KeyError):
        return []


def _labels(summary: Mapping[str, Any]) -> Mapping[str, str]:
    return summary.get("Labels") or (summary.get("Config") or {}).get("Labels") or {}


def _status(summary: Mapping[str, Any]) -> str:
    state = summary.get("State")
    if isinstance(state, Mapping):  # an inspect
        return str(state.get("Status", ""))
    return str(state or "")  # a list summary


def _network_key(summary: Mapping[str, Any]) -> str | None:
    return _labels(summary).get(ENVIRONMENT_LABEL_SANDBOX_NETWORK) or None


def no_egress() -> EgressSettings:
    """No egress proxy: an internet-enabled start is refused (before the
    URL or the pool is ever used)."""
    return EgressSettings(
        proxy_container=None,
        proxy_url=f"http://{EGRESS_PROXY_ALIAS}:{DEFAULT_EGRESS_PROXY_BIND.rpartition(':')[2]}",
        pool=IPv4Network(DEFAULT_ENVIRONMENT_SANDBOX_NETWORK_POOL),
    )


def _running(summary: Mapping[str, Any]) -> bool:
    state = summary.get("State")
    if isinstance(state, Mapping):  # an inspect
        return bool(state.get("Running"))
    return state == "running"  # a list summary


def _limits(summary: Mapping[str, Any]) -> tuple[float, int]:
    """``(CPUs, memory bytes)`` the sandbox was created with, read from its inspect's host config
    (a sandbox's size is no longer one constant); a reading that lacks them
    has today's."""
    host = summary.get("HostConfig") or {}
    nano = host.get("NanoCpus")
    memory = host.get("Memory")
    return (
        nano / 1_000_000_000
        if isinstance(nano, int) and nano > 0
        else (ENVIRONMENT_CONTAINER_NANO_CPUS / 1_000_000_000),
        memory if isinstance(memory, int) and memory > 0 else ENVIRONMENT_CONTAINER_MEMORY_BYTES,
    )


def _cpu_percent(sample: Mapping[str, Any], limit_cores: float) -> float:
    """The share of the sandbox's CPU limit used between the two samples in a
    Docker stats reading (Docker's own formula: the container's CPU time over
    the host's, times the CPUs online), 0 when the deltas are unusable."""
    cpu = sample.get("cpu_stats") or {}
    pre = sample.get("precpu_stats") or {}
    try:
        usage = (cpu.get("cpu_usage") or {}).get("total_usage", 0) - (
            (pre.get("cpu_usage") or {}).get("total_usage", 0)
        )
        system = (cpu.get("system_cpu_usage") or 0) - (pre.get("system_cpu_usage") or 0)
        online = cpu.get("online_cpus") or len((cpu.get("cpu_usage") or {}).get("percpu_usage", []))
    except TypeError:
        return 0.0
    if usage <= 0 or system <= 0 or not online:
        return 0.0
    cores_used = usage / system * online
    return round(min(cores_used / limit_cores * 100, 100.0), 1)


def _memory(sample: Mapping[str, Any], configured: int) -> tuple[int, int]:
    """`(used, limit)` bytes: the cgroup's usage minus reclaimable page cache
    (`inactive_file` on cgroup v2, `total_inactive_file` / `cache` on v1),
    against the sandbox's limit."""
    memory = sample.get("memory_stats") or {}
    detail = memory.get("stats") or {}
    used = int(memory.get("usage") or 0)
    for key in ("inactive_file", "total_inactive_file", "cache"):
        if key in detail:
            used = max(used - int(detail[key]), 0)
            break
    limit = int(memory.get("limit") or 0)
    if limit <= 0 or limit > configured:
        limit = configured
    return used, limit


@dataclasses.dataclass
class _ExecEntry:
    """A command a caller named (`call_id`), so that it can be stopped on purpose."""

    task: asyncio.Task | None
    finished: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)


class SandboxService:
    def __init__(
        self,
        docker: DockerHandle,
        *,
        runtime: str,
        max_output_bytes: int,
        egress: EgressSettings | None = None,
        clock: Clock = time.time,
        service_run_commands: Mapping[str, tuple[str, ...]] | None = None,
        service_session_commands: Mapping[str, tuple[str, ...]] | None = None,
        uid_pool: CallUidPool | None = None,
        runner_id: str = DEFAULT_SANDBOX_RUNNER_ID,
        gpu_setting: GpuSetting | None = None,
        gpu_probe: ProbeRunner | None = None,
        daemon_timing: DaemonTiming | None = None,
    ) -> None:
        self._handle = docker
        # This runner acts only on sandboxes it owns.
        self.runner_id = runner_id
        self._runtime = runtime
        self._max_output_bytes = max_output_bytes
        # The GPUs this runner offers. `verify_gpus` checks them at boot (probe
        # containers) and fills `gpus`; who holds which is never kept here, only read back from
        # the containers' `collhive.gpu` labels. The lock makes "find a free GPU, create the
        # sandbox that takes it" one step, so two starts never pick the same GPU.
        self._gpu_setting = gpu_setting or GpuSetting()
        self._gpu_probe = gpu_probe or self._docker_probe
        self.gpus: list[GpuDevice] = []
        self._gpu_lock = asyncio.Lock()
        self.book = LeaseBook(clock)
        # None: no egress proxy, so a start with internet access is refused.
        self.networks = SandboxNetworks(docker, egress or no_egress(), clock, runner_id)
        # Images a rebuild untagged while a sandbox still held them: dangling,
        # so no `collhive-env/*` reference reaches them. Only these dangling
        # images are pruned — not every dangling `collhive.managed` image, since
        # an image built FROM a collhive-env image inherits that label and
        # cannot be told apart. In memory, best effort: a runner restart
        # forgets them.
        self.superseded_images: set[str] = set()
        # Tags the prune must keep: an environment's
        # fallback image while its newest build failed or is running. Sent by
        # the orchestrator (`PUT /images/protected`); in memory, so a restart
        # forgets them until the next reconcile (the prune age restarts at
        # the runner's start, so nothing is pruned meanwhile).
        self.protected_tags: frozenset[str] = frozenset()
        # Service calls. ONE uid pool for this runner (a uid's
        # process limit is host-wide), the per-sandbox call state, and the
        # shim's run commands (tests substitute stand-ins).
        self.call_uids = uid_pool or CallUidPool()
        self.calls = ServiceCallBook()
        # The live views of the calls in flight (`stream_hub`): in memory, like the call book.
        self.streams = StreamHub()
        # The daemons of service sandboxes (`service_daemons`): in memory, like the uid pool.
        self.daemons = DaemonManager(timing=daemon_timing)
        self._run_commands = dict(service_run_commands or SERVICE_RUN_COMMANDS)
        # Kept-open processes (`process_sessions`), keyed by the caller.
        self.sessions = SessionManager(
            self,
            commands=dict(service_session_commands or SERVICE_SESSION_COMMANDS),
            clock=clock,
        )
        self._call_tasks: set[asyncio.Task] = set()
        # Commands with a name, in flight: (sandbox id, call id) -> entry.
        self._execs: dict[tuple[str, str], _ExecEntry] = {}
        # Stops that arrived before their command registered, and commands that have ended:
        # (sandbox id, call id) -> when to forget it (see `cancel_exec`).
        self._stopped_calls: dict[tuple[str, str], float] = {}
        self._ended_calls: dict[tuple[str, str], float] = {}
        # What the sweep last measured of the service-data volumes (`service_data`).
        self.data_usage = ServiceDataUsage(clock)
        # One lock per service id around (ensure volume + init + sandbox create) and the
        # removal of its volume, so a DELETE cannot land between the two (Docker would make
        # the volume again, root:root 0755).
        self._data_locks: dict[str, asyncio.Lock] = {}
        # Whether the startup adoption (leftovers of a previous runner) has
        # run once; retried from the sweep until it has.
        self._adopted = False
        # When the foreign-sandbox warning last went out, and the foreign
        # sandboxes whose unreadable lease was already logged.
        self._foreign_warned_at: float | None = None
        self._foreign_unreadable: set[str] = set()

    def protect_images(self, tags: list[str]) -> None:
        self.protected_tags = frozenset(tags)

    # -- the Docker connection --

    async def reachable(self) -> bool:
        return await self._handle.reachable()

    async def host_capacity(self) -> tuple[int | None, int | None]:
        """The Docker host's ``(CPUs, memory MiB)`` for ``/healthz``."""
        return await self._handle.host_capacity()

    async def warn_if_no_swap_limit(self) -> bool:
        """Log one WARNING when the daemon cannot enforce the no-swap limit on a
        sandbox (a host without swap accounting, e.g. some WSL kernels): the
        create is accepted and the limit silently not applied.
        Warns, never refuses. Returns whether it warned."""
        if await self._handle.swap_limit_supported() is not False:
            return False
        logger.warning(
            "the Docker daemon reports no swap limit support: the 'no swap' limit on a "
            "sandbox (memory == memory+swap) is NOT enforced, so a sandbox can swap "
            "without limit. Enable swap accounting on the host kernel to restore it."
        )
        return True

    async def aclose(self) -> None:
        await self._handle.aclose()

    def _owns(self, summary: Mapping[str, Any]) -> bool:
        return runner_owns(_labels(summary), self.runner_id)

    def _docker(self) -> Any:
        return self._handle.client()  # DockerUnavailableError -> 503 in the app

    # -- lookups --

    def _info(self, sandbox_id: str, summary: Mapping[str, Any], lease: Lease) -> SandboxInfo:
        labels = _labels(summary)
        # An inspect's top-level "Image" is the image id; its Config.Image and
        # a list summary's "Image" are the tag the sandbox was created from.
        image = (summary.get("Config") or {}).get("Image") or summary.get("Image") or ""
        return SandboxInfo(
            sandbox_id=sandbox_id,
            environment_id=labels.get(ENVIRONMENT_LABEL_ENVIRONMENT_ID, ""),
            session_id=labels.get(ENVIRONMENT_LABEL_SESSION_ID, ""),
            definition_hash=labels.get(ENVIRONMENT_LABEL_DEFINITION_HASH, ""),
            image=image,
            running=_running(summary),
            created_at=float(lease.created_at),
            last_used_at=self.book.last_used(sandbox_id, lease),
            expires_at=self.book.expires_at(sandbox_id, lease),
            deadline=lease.deadline,
            internet_access=_network_key(summary) is not None,
            idle_ttl=lease.idle_ttl,
            max_lifetime=lease.max_lifetime,
            gpu_id=labels.get(ENVIRONMENT_LABEL_GPU) or None,
        )

    async def _live(self, sandbox_id: str) -> tuple[Mapping[str, Any], Lease]:
        """The sandbox's inspect and lease, or `SandboxGoneError`. A sandbox
        found past its lease (the sweep has not run yet) is removed now."""
        try:
            container = await self._docker().containers.get(sandbox_id)
        except DockerError as exc:
            if exc.status == 404:
                self.book.forget(sandbox_id)
                self._drop_call_state(sandbox_id)
                raise SandboxGoneError(sandbox_id) from exc
            raise
        summary = container_data(container)
        if _labels(summary).get(ENVIRONMENT_LABEL_MANAGED) != "true" or not self._owns(summary):
            raise SandboxGoneError(sandbox_id)  # never reveal a foreign container
        lease = lease_from_labels(_labels(summary))
        if (
            lease is None
            or not _running(summary)
            or self.book.expired(sandbox_id, lease, busy=self.calls.busy(sandbox_id))
        ):
            await self._remove(sandbox_id, reason="lease expired", summary=summary)
            raise SandboxGoneError(sandbox_id)
        return summary, lease

    def _backend(self, sandbox_id: str) -> DockerWorkspaceBackend:
        return DockerWorkspaceBackend(
            self._docker(),
            max_output_bytes=self._max_output_bytes,
            ref=WorkspaceRef(provider=PROVIDER, id=sandbox_id),
        )

    # -- the API's operations --

    async def create(self, request: CreateSandboxRequest) -> SandboxInfo:
        if request.gpu == EnvironmentGpu.NONE:
            return await self._create_on_network(request, gpu=None)
        if self._runtime != "runc":
            raise SandboxRequestError(
                409,
                {
                    "code": GPU_UNAVAILABLE_CODE,
                    "message": (
                        f"The sandbox runtime on this runner is {self._runtime}; a GPU sandbox "
                        "runs under runc only."
                    ),
                },
            )
        async with self._gpu_lock:
            gpu = await self._pick_gpu(EnvironmentGpu(request.gpu))
            return await self._create_on_network(request, gpu=gpu)

    async def _create_on_network(
        self, request: CreateSandboxRequest, *, gpu: GpuDevice | None
    ) -> SandboxInfo:
        if not request.internet_access:
            return await self._create(request, egress=None, gpu=gpu)
        try:
            egress = await self.networks.open(self._egress_rule(request))
        except EgressUnavailableError as exc:
            raise SandboxRequestError(
                409, {"code": EGRESS_UNAVAILABLE_CODE, "message": str(exc)}
            ) from exc
        except SandboxNetworkPoolExhaustedError as exc:
            raise SandboxRequestError(
                409, {"code": NETWORK_POOL_EXHAUSTED_CODE, "message": str(exc)}
            ) from exc
        try:
            return await self._create(request, egress=egress, gpu=gpu)
        except BaseException:
            # Nothing runs on the network: never leave it behind.
            await self.networks.close(egress.key)
            raise
        finally:
            self.networks.release(egress.key)

    @staticmethod
    def _egress_rule(request: CreateSandboxRequest) -> EgressRule | None:
        """The rule a sandbox's network is published with: None (the default, `public_web`) when
        the request names none. An ENVIRONMENT sandbox's allowlist is public-only and reports its
        refusals under the environment's id; a service's is exactly what it asked for."""
        if request.egress is None:
            return None
        if request.service is None and isinstance(request.egress, AllowlistEgress):
            return request.egress.to_environment_rule(request.environment_id)
        return request.egress.to_rule()

    async def egress_refusals(self) -> bytes:
        """`GET /egress/refusals`: the proxy's refusal report as it wrote it, or the empty
        report when there is none yet. Not interpreted here."""
        return await asyncio.to_thread(read_refusal_report, self.networks.settings.reports_file)

    # -- GPUs --

    async def verify_gpus(self) -> None:
        """Check every GPU `SANDBOX_RUNNER_GPUS` names with a probe container, at boot; raises
        `GpuCheckError` (a `SandboxRunnerConfigError`) naming the reason, which the lifespan turns
        into a refusal to start. Does nothing when the setting is `none`."""
        if not self._gpu_setting.enabled:
            return
        if not await self.reachable():
            raise GpuCheckError(
                "SANDBOX_RUNNER_GPUS is set but Docker is not reachable, so the GPUs cannot be "
                "checked. Start Docker, or set SANDBOX_RUNNER_GPUS=none."
            )
        await self._remove_leftover_probes()
        self.gpus = await check_gpus(self._gpu_setting, self._gpu_probe)
        logger.info(
            "GPUs offered: %s",
            ", ".join(
                f"{g.id} ({g.model}, "
                f"{f'{g.memory_mib} MiB' if g.memory_mib else 'memory not reported'})"
                for g in self.gpus
            ),
        )

    async def _remove_leftover_probes(self) -> int:
        """Remove this runner's own probe containers a crashed boot left behind."""
        wanted = json.dumps({"label": [f"{ENVIRONMENT_LABEL_GPU_PROBE}=true"]})
        removed = 0
        for container in await self._docker().containers.list(all="1", filters=wanted):
            labels = _labels(container_data(container))
            # A sandbox can inherit the probe label from its image: never touch a managed one.
            if labels.get(ENVIRONMENT_LABEL_MANAGED) == "true" or not self._owns(
                container_data(container)
            ):
                continue
            with suppress(DockerError):
                await self._docker().containers.container(container.id).delete(force=True)
                removed += 1
        return removed

    async def _docker_probe(self, body: dict[str, Any]) -> ProbeResult:
        """Run one probe container on the runner's Docker and remove it."""
        docker = self._docker()
        container = None
        # Marked as this runner's probe, so a boot after a crash removes what it left.
        body = {
            **body,
            "Labels": {
                ENVIRONMENT_LABEL_GPU_PROBE: "true",
                ENVIRONMENT_LABEL_RUNNER_ID: self.runner_id,
            },
        }
        try:
            await self._ensure_probe_image(str(body["Image"]))
            async with asyncio.timeout(GPU_PROBE_TIMEOUT_SECONDS):
                container = await docker.containers.create(config=body)
                await container.start()
                outcome = await container.wait()
                lines = await container.log(stdout=True, stderr=True)
        except DockerError as exc:
            raise ProbeFailedError(f"Docker refused the probe: {exc.message}") from exc
        except TimeoutError as exc:
            raise ProbeFailedError("the probe did not finish in time") from exc
        finally:
            if container is not None:
                with suppress(DockerError):
                    await container.delete(force=True)
        code = outcome.get("StatusCode") if isinstance(outcome, Mapping) else None
        return ProbeResult(
            exit_code=code if isinstance(code, int) else -1,
            output="".join(lines)[:GPU_PROBE_OUTPUT_MAX_BYTES],
        )

    async def _ensure_probe_image(self, image: str) -> None:
        docker = self._docker()
        try:
            await docker.images.inspect(image)
            return
        except DockerError as exc:
            if exc.status != 404:
                raise
        try:
            async with asyncio.timeout(GPU_PROBE_IMAGE_PULL_SECONDS):
                async for _chunk in docker.images.pull(image, stream=True):
                    pass
        except TimeoutError as exc:
            raise ProbeFailedError(f"pulling {image} for the probe timed out") from exc

    async def _gpu_holders(self) -> dict[str, GpuHolder]:
        containers = await self._docker().containers.list(all="1", filters=_MANAGED_FILTER)
        return holders_from_containers(
            [(c.id, _labels(container_data(c))) for c in containers], self.gpus
        )

    async def _pick_gpu(self, wanted: EnvironmentGpu) -> GpuDevice:
        """One free GPU of the wanted kind, or a 409: `gpu_unavailable` when the runner offers
        none of that kind, `gpu_busy` when all are held (never a wait)."""
        offered = [g for g in self.gpus if g.vendor in vendors_for(wanted)]
        kind = "GPU" if wanted is EnvironmentGpu.ANY else f"{GPU_VENDOR_LABELS[wanted.value]} GPU"
        if not offered:
            raise SandboxRequestError(
                409,
                {
                    "code": GPU_UNAVAILABLE_CODE,
                    "message": f"There is no {kind} on this runner.",
                },
            )
        held = await self._gpu_holders()
        gpu = pick_free_gpu(self.gpus, held, wanted)
        if gpu is None:
            total = len(offered)
            raise SandboxRequestError(
                409,
                {
                    "code": GPU_BUSY_CODE,
                    "message": (
                        f"All {total} {kind}{'' if total == 1 else 's'} on this runner "
                        "are in use; try again when a session ends."
                    ),
                },
            )
        return gpu

    async def gpu_report(self) -> list[GpuReport]:
        """The GPUs this runner offers and who holds each, for `/healthz`."""
        if not self.gpus:
            return []
        try:
            held = await self._gpu_holders()
        except (DockerError, DockerUnavailableError, OSError):
            held = {}
        return [
            GpuReport(
                id=g.id,
                vendor=g.vendor.value,
                model=g.model,
                memory_mib=g.memory_mib,
                index=g.index,
                held_by=(
                    GpuHolderReport(
                        sandbox_id=held[g.id].sandbox_id,
                        environment_id=held[g.id].environment_id,
                        session_id=held[g.id].session_id,
                    )
                    if g.id in held
                    else None
                ),
            )
            for g in self.gpus
        ]

    async def _create(
        self,
        request: CreateSandboxRequest,
        *,
        egress: SandboxEgress | None,
        gpu: GpuDevice | None = None,
    ) -> SandboxInfo:
        storage = request.service.storage if request.service is not None else None
        if storage is None:
            return await self._create_unlocked(request, egress=egress, gpu=gpu)
        async with self._data_locks.setdefault(storage.service_id, asyncio.Lock()):
            return await self._create_unlocked(request, egress=egress, gpu=gpu)

    async def _create_unlocked(
        self,
        request: CreateSandboxRequest,
        *,
        egress: SandboxEgress | None,
        gpu: GpuDevice | None = None,
    ) -> SandboxInfo:
        daemons = (request.service.daemons or []) if request.service is not None else []
        # A workspace's own daemons (a service's are in `service`).
        workspace_daemons = (request.daemons or []) if request.service is None else []
        daemon_uids: list[int] = []
        if (daemons or workspace_daemons) and not self._adopted:
            # Daemon uids come from a pool that knows nothing of an older runner's sandboxes
            # until the adoption has removed them: run it now, and refuse while it cannot.
            await self.adopt_service_sandboxes()
            if not self._adopted:
                raise SandboxRequestError(
                    409,
                    {
                        "code": DAEMON_UIDS_EXHAUSTED_CODE,
                        "message": "the runner has not finished removing the sandboxes a "
                        "previous run left with daemons; try again shortly",
                    },
                )
        if workspace_daemons:
            try:
                daemon_uids = self.daemons.reserve(len(workspace_daemons))
            except DaemonUidsExhaustedError as exc:
                raise SandboxRequestError(
                    409, {"code": DAEMON_UIDS_EXHAUSTED_CODE, "message": str(exc)}
                ) from exc
        try:
            return await self._create_with_daemons(
                request, egress, gpu, daemons, workspace_daemons, daemon_uids
            )
        except BaseException:
            # Nothing supervises them yet: the uids go back (a started sandbox that fails later
            # is removed through `_remove`, which hands them back with the supervision).
            if daemon_uids and not self.daemons.owns(daemon_uids):
                self.daemons.unreserve(daemon_uids)
            raise

    async def _create_with_daemons(
        self,
        request: CreateSandboxRequest,
        egress: SandboxEgress | None,
        gpu: GpuDevice | None,
        daemons: list,
        workspace_daemons: list,
        daemon_uids: list[int],
    ) -> SandboxInfo:
        spec = ContainerSpec(
            image=sandbox_image_tag(request.environment_id, request.definition_hash),
            environment_id=request.environment_id,
            session_id=request.session_id,
            definition_hash=request.definition_hash,
            runtime=self._runtime,
            idle_ttl=request.idle_ttl,
            max_lifetime=request.max_lifetime,
            created_at=int(self.book.clock()),
            egress=egress,
            runner_id=self.runner_id,
            service_max_concurrent_calls=(
                request.service.max_concurrent_calls if request.service is not None else None
            ),
            service_memory_mib=(
                request.service.memory_mib if request.service is not None else None
            ),
            service_call_nproc=(
                request.service.call_nproc if request.service is not None else None
            ),
            service_data_id=(
                request.service.storage.service_id
                if request.service is not None and request.service.storage is not None
                else None
            ),
            service_data_size_mb=(
                request.service.storage.size_mb
                if request.service is not None and request.service.storage is not None
                else None
            ),
            service_data_unlock=bool(
                request.service is not None
                and request.service.storage is not None
                and request.service.storage.unlock
            ),
            service_daemon_count=len(daemons),
            service_proxy_env=bool(
                request.service is not None and request.service.proxy_env and egress is not None
            ),
            service_daemon_memory_mib=sum(d.memory_mib for d in daemons),
            service_daemon_processes=sum(d.max_processes for d in daemons),
            daemon_defs=tuple(
                d.model_dump_json(exclude_none=True, by_alias=False) for d in workspace_daemons
            ),
            daemon_uids=tuple(daemon_uids),
            daemon_stdin=bool(request.daemon_stdin or request.daemon_env),
            # The size CollHive asked for; a service's CPUs are in `service`.
            cpus=request.service.cpus if request.service is not None else request.cpus,
            memory_mib=request.memory_mib,
            work_mib=request.work_mib,
            gpu=gpu,
        )
        if spec.service_data_id is not None:
            # The service's volume, created if missing and its root made shareable between
            # the calls' uids, BEFORE the sandbox that mounts it. Nothing is left to clean.
            try:
                await check_data_folder_engine(self._docker())
                await ensure_service_data_volume(
                    self._docker(),
                    image=spec.image,
                    service_id=spec.service_data_id,
                    runner_id=self.runner_id,
                    runtime=self._runtime,
                )
            except ServiceDataError as exc:
                if exc.status == 404:
                    raise SandboxRequestError(
                        404, ImageMissingDetail(message=str(exc)).model_dump()
                    ) from exc
                raise SandboxRequestError(exc.status, str(exc)) from exc
            # Full: this sandbox mounts the folder read-only (and so does every one after it,
            # until the volume is under the limit again).
            locked = await self.data_usage.locked_at_create(
                self._docker(), self.runner_id, spec.service_data_id, spec.service_data_size_mb
            )
            # ... unless the caller needs it writable anyway (a `forget_user` hook call).
            spec = dataclasses.replace(
                spec, service_data_readonly=locked and not spec.service_data_unlock
            )
        backend = DockerWorkspaceBackend(
            self._docker(), max_output_bytes=self._max_output_bytes, spec=spec
        )
        try:
            await backend.working_dir()
        except SandboxImageMissingError as exc:
            # A distinct answer — 404 with the `image_missing` code — the
            # caller rebuilds the image and retries;
            # nothing was created.
            raise SandboxRequestError(
                404, ImageMissingDetail(message=str(exc)).model_dump()
            ) from exc
        except WorkspaceError as exc:
            if backend.ref is not None:
                # Created but not started: never leave it behind.
                await backend.destroy()
            raise SandboxRequestError(409, str(exc)) from exc
        assert backend.ref is not None
        sandbox_id = backend.ref.id
        if request.service is not None and egress is not None:
            try:
                host, port = await self.networks.proxy_endpoint(egress.key)
                await backend.write_bytes(
                    SERVICE_PROXYCHAINS_CONF_PATH, proxychains_conf(host, port)
                )
            except (EgressUnavailableError, WorkspaceError) as exc:
                await backend.destroy()
                raise SandboxRequestError(
                    409, {"code": EGRESS_UNAVAILABLE_CODE, "message": str(exc)}
                ) from exc
        self.book.renew(sandbox_id)
        summary, lease = await self._live(sandbox_id)
        if workspace_daemons:
            self.daemons.start_workspace(
                sandbox_id,
                workspace_daemons,
                daemon_uids,
                self._backend(sandbox_id),
                stdin=base64.b64decode(request.daemon_stdin) if request.daemon_stdin else None,
                settings_env=request.daemon_env,
            )
        if daemons:
            # After the sandbox (and its proxychains config) exist: a detached exec per daemon,
            # as its own uid. They never renew the lease.
            try:
                self.daemons.start(
                    sandbox_id,
                    daemons,
                    self._backend(sandbox_id),
                    proxychains=_network_key(summary) is not None,
                    proxy_env=proxy_env_of(summary),
                    data_dir=has_service_data(summary),
                    data_readonly=data_readonly_mounted(summary),
                )
            except DaemonUidsExhaustedError as exc:
                await self._remove(sandbox_id, reason="no free daemon uid", summary=summary)
                raise SandboxRequestError(
                    409, {"code": DAEMON_UIDS_EXHAUSTED_CODE, "message": str(exc)}
                ) from exc
        return self._info(sandbox_id, summary, lease)

    async def list(self) -> list[SandboxInfo]:
        sandboxes = []
        for container in await self._docker().containers.list(all="1", filters=_MANAGED_FILTER):
            summary = container_data(container)
            if not self._owns(summary):
                continue
            lease = lease_from_labels(_labels(summary))
            if lease is not None:
                sandboxes.append(self._info(container.id, summary, lease))
        return sandboxes

    async def stats(self, sandbox_id: str) -> SandboxStats:
        """One resource reading for the View page: Docker's stats
        for the container (one sample, no streaming, bounded) plus the
        workspace's disk use. Reading it does NOT renew the lease: looking at
        a sandbox must never keep it alive."""
        summary, _lease = await self._live(sandbox_id)
        cpu_limit, memory_limit = _limits(summary)
        try:
            async with asyncio.timeout(SANDBOX_STATS_TIMEOUT_SECONDS):
                container = await self._docker().containers.get(sandbox_id)
                samples = await container.stats(stream=False)
        except DockerError as exc:
            if exc.status == 404:
                self.book.forget(sandbox_id)
                raise SandboxGoneError(sandbox_id) from exc
            raise
        except TimeoutError as exc:
            raise SandboxRequestError(504, "Docker did not answer the stats read in time") from exc
        sample = samples[-1] if samples else {}
        used, limit = _memory(sample, memory_limit)
        cpu_percent = _cpu_percent(sample, cpu_limit)
        disk_used: int | None = None
        disk_limit: int | None = None
        backend = self._backend(sandbox_id)
        try:
            usage = await backend.disk_usage(await backend.working_dir())
        except WorkspaceUnavailableError as exc:
            self.book.forget(sandbox_id)
            raise SandboxGoneError(sandbox_id) from exc
        except WorkspaceError:
            usage = None  # the memory and CPU reading still stands
        if usage is not None:
            disk_used, disk_limit = usage
        return SandboxStats(
            cpu_percent=cpu_percent,
            cpu_limit_cores=cpu_limit,
            memory_used_bytes=used,
            memory_limit_bytes=limit,
            disk_used_bytes=disk_used,
            disk_limit_bytes=disk_limit,
        )

    async def processes(self, sandbox_id: str) -> ProcessList:
        """The sandbox's processes — program name, pid, running time, CPU and
        memory, never a command line (`DockerWorkspaceBackend.list_processes`).
        Does not renew the lease."""
        await self._live(sandbox_id)
        try:
            found, truncated = await self._backend(sandbox_id).list_processes(
                SANDBOX_PROCESS_LIST_MAX_ENTRIES
            )
        except WorkspaceUnavailableError as exc:
            self.book.forget(sandbox_id)
            raise SandboxGoneError(sandbox_id) from exc
        except WorkspaceError as exc:
            raise SandboxRequestError(409, "the processes could not be listed") from exc
        return ProcessList(
            processes=[
                ProcessInfo(
                    pid=p.pid,
                    name=p.name,
                    running_seconds=p.running_seconds,
                    cpu_percent=p.cpu_percent,
                    memory_bytes=p.memory_bytes,
                )
                for p in found
            ],
            truncated=truncated,
        )

    async def heartbeat(self, sandbox_id: str) -> HeartbeatResponse:
        _summary, lease = await self._live(sandbox_id)
        self.book.renew(sandbox_id)
        return HeartbeatResponse(
            sandbox_id=sandbox_id,
            expires_at=self.book.expires_at(sandbox_id, lease),
            deadline=lease.deadline,
        )

    async def exec(
        self,
        sandbox_id: str,
        argv: list[str],
        timeout: float,
        stream: StreamSpec | None = None,
        *,
        declared: bool = False,
        call_id: str | None = None,
        stdin: bytes | None = None,
        env: Mapping[str, str] | None = None,
    ) -> ExecResponse:
        """Run *argv* in the sandbox. A sandbox with daemons first waits for them (see
        `_daemon_gate`; *declared*: the command is a declared tool, which a daemon that will not
        run again refuses). With a *stream* spec the command may stream a live view:
        the runner starts the channel's relay first (as the sandbox user), the command finds
        `COLLHIVE_STREAM` and `collhive-stream`, and the response says what it streamed. A
        channel that cannot start never stops the command: it runs with none. With a *call_id*
        the command can be stopped on purpose (`cancel_exec`). *stdin*: what the command
        reads on its stdin (a tool's secret inputs); never logged. *env*: extra variables for this
        one command (a workspace's ordinary settings); never logged."""
        if call_id is None:
            return await self._exec_stream(sandbox_id, argv, timeout, stream, declared, stdin, env)
        key = (sandbox_id, call_id)
        if self._recalled(self._stopped_calls, key):
            # Its stop arrived first (and restarted the daemons): it never runs.
            self._stopped_calls.pop(key, None)
            raise asyncio.CancelledError
        entry = _ExecEntry(task=asyncio.current_task())
        self._execs[key] = entry
        try:
            return await self._exec_stream(sandbox_id, argv, timeout, stream, declared, stdin, env)
        finally:
            entry.finished.set()
            if self._execs.get(key) is entry:
                del self._execs[key]
            self._remember(self._ended_calls, key)

    def _remember(self, memory: dict[tuple[str, str], float], key: tuple[str, str]) -> None:
        now = self.book.clock()
        for old in [k for k, until in memory.items() if until <= now]:
            del memory[old]
        memory[key] = now + SANDBOX_RUNNER_EXEC_STOP_MEMORY_SECONDS

    def _recalled(self, memory: dict[tuple[str, str], float], key: tuple[str, str]) -> bool:
        until = memory.get(key)
        return until is not None and until > self.book.clock()

    async def cancel_exec(self, sandbox_id: str, call_id: str) -> ExecCancelResponse:
        """The caller stopped a command on purpose (the employee's Stop): stop it, reap what it
        left and, in a sandbox with daemons, restart them (what the command did to their state
        is unknown). A command that is already over answers `stopped: false`. A caller that
        merely went away (a crash, a drain, a timeout, a proxy) stops the command the same way
        but never restarts anything: only this route does."""
        key = (sandbox_id, call_id)
        entry = self._execs.get(key)
        if entry is None and not self._recalled(self._ended_calls, key):
            # Not registered yet (the stop overtook its request) and not over: remember the
            # stop, so the command never runs when it arrives, and restart now as for any Stop.
            await self._live(sandbox_id)
            self._remember(self._stopped_calls, key)
            restarted = await self._reap_then_restart_daemons(sandbox_id)
            return ExecCancelResponse(stopped=True, daemons_restarted=restarted)
        if entry is None or entry.task is None or entry.finished.is_set():
            return ExecCancelResponse(stopped=False, daemons_restarted=False)
        entry.task.cancel()
        with suppress(TimeoutError):
            await asyncio.wait_for(entry.finished.wait(), SANDBOX_RUNNER_EXEC_CANCEL_WAIT_SECONDS)
        restarted = await self._reap_then_restart_daemons(sandbox_id)
        return ExecCancelResponse(stopped=True, daemons_restarted=restarted)

    async def _exec_stream(
        self,
        sandbox_id: str,
        argv: list[str],
        timeout: float,
        stream: StreamSpec | None,
        declared: bool,
        stdin: bytes | None = None,
        env: Mapping[str, str] | None = None,
    ) -> ExecResponse:
        if stream is None:
            return await self._exec_command(
                sandbox_id, argv, timeout, stdin, declared=declared, call_env=env
            )
        await self._live(sandbox_id)
        backend = self._backend(sandbox_id)
        directory = stream_directory(stream.call_id)
        pump, call_stream = await self._open_stream(
            backend,
            sandbox_id,
            stream,
            user=None,
            directory=directory,
            scrub=stdin_values(stdin),
        )
        try:
            response = await self._exec_command(
                sandbox_id,
                argv,
                timeout,
                stdin=stdin,
                stream_env=stream_env(stream, directory) if call_stream is not None else None,
                declared=declared,
                streaming=call_stream is not None,
                call_env=env,
            )
            response.stream = await self._close_stream(pump, call_stream, stop=True)
            return response
        except BaseException:
            # Whatever went wrong, the relay and its directory do not stay behind.
            if pump is not None:
                with suppress(Exception):
                    await asyncio.shield(pump.stop())
            raise
        finally:
            if pump is not None:
                pump.abandon()
            # Over, with or without a channel: a viewer arriving late is told so (410).
            self.streams.note_ended(sandbox_id, stream.call_id)

    async def _exec_command(
        self,
        sandbox_id: str,
        argv: list[str],
        timeout: float,
        stdin: bytes | None = None,
        *,
        stream_env: Mapping[str, str] | None = None,
        declared: bool = False,
        streaming: bool = False,
        call_env: Mapping[str, str] | None = None,
    ) -> ExecResponse:
        summary, _lease = await self._live(sandbox_id)
        self.book.renew(sandbox_id)
        timeout, restarted = await self._daemon_gate(
            sandbox_id, summary, timeout, strict=declared, lenient=not declared
        )
        # Every command of a sandbox with daemons knows what they are doing.
        daemons_env = (
            {ENVIRONMENT_DAEMONS_ENV: self.daemons.environment_json(sandbox_id)}
            if ENVIRONMENT_LABEL_DAEMONS in _labels(summary)
            else None
        )
        try:
            backend = self._backend(sandbox_id)
            if streaming:
                result = await backend.run_streaming(
                    argv,
                    timeout=timeout,
                    env={**(call_env or {}), **(stream_env or {}), **(daemons_env or {})},
                    **({"stdin": stdin} if stdin else {}),
                )
            else:
                result = await backend.run(
                    argv,
                    timeout=timeout,
                    env={**(call_env or {}), **(daemons_env or {})} or None,
                    **({"stdin": stdin} if stdin else {}),
                )
        except WorkspaceTimeoutError as exc:
            # A timeout leaves the daemons exactly as they are: only the command was stopped.
            return ExecResponse(
                outcome="timeout",
                exit_code=None,
                stdout=exc.stdout,
                stderr=exc.stderr,
                daemons_restarted=restarted,
            )
        except WorkspaceOutputLimitError as exc:
            return ExecResponse(
                outcome="output_limit",
                exit_code=None,
                stdout=exc.stdout,
                stderr=exc.stderr,
                daemons_restarted=restarted,
            )
        except asyncio.CancelledError:
            # The caller went away or stopped the command: it was force-stopped (the backend
            # reaps it). Whether the daemons restart too is the explicit stop's business
            # (`cancel_exec`), never a disconnect's.
            raise
        except SandboxDestroyedError as exc:
            # The stop could not be cleaned up: the sandbox is gone now, and
            # the next call on it answers "sandbox gone". Its network goes too.
            self.book.forget(sandbox_id)
            await self._close_network(summary)
            return ExecResponse(
                outcome="sandbox_destroyed", exit_code=None, stdout=exc.stdout, stderr=exc.stderr
            )
        except WorkspaceUnavailableError as exc:
            self.book.forget(sandbox_id)
            raise SandboxGoneError(sandbox_id) from exc
        finally:
            self.book.renew(sandbox_id)
        return ExecResponse(
            outcome="completed",
            exit_code=result.exit_code,
            stdout=result.stdout,
            stderr=result.stderr,
            daemons_restarted=restarted,
        )

    # -- a workspace's daemons --

    async def _daemon_gate(
        self,
        sandbox_id: str,
        summary: Mapping[str, Any],
        budget: float,
        *,
        strict: bool,
        lenient: bool,
        claim: bool = True,
    ) -> tuple[float, list[str] | None]:
        """Before a command, an `exec` or a file tool of a sandbox WITH daemons: wait (within
        *budget* seconds) for the daemons that are starting or restarting, 409
        `daemon_not_ready` naming the one that is not ready, with the end of its log. *strict*
        (a declared tool) also refuses a daemon that will not run again; *lenient* runs
        anyway when one will not. Returns the time left and the names of the daemons restarted
        since a command was last told (None: none). A sandbox without daemons: nothing, at no
        cost."""
        if ENVIRONMENT_LABEL_DAEMONS not in _labels(summary):
            return budget, None
        if not self.daemons.has(sandbox_id):
            # Nothing supervises its daemons (an adoption that could not): it goes, and the
            # caller's next call starts a fresh one.
            await self._remove(sandbox_id, reason="its daemons were lost", summary=summary)
            raise SandboxGoneError(sandbox_id)
        # The wait is the command's own activity: the sandbox is busy while it lasts.
        self.book.renew(sandbox_id)
        # The first command of a session waits for the daemons as part of the session's start:
        # each is bounded by its own ready timeout, and the command then has its full time. A
        # later one waiting for a restart spends its own time on it.
        first = claim and self.daemons.claim_first_command(sandbox_id)
        self.calls.wait_begin(sandbox_id)
        try:
            waited = await self.daemons.wait_ready(
                sandbox_id,
                SERVICE_DAEMON_READY_TIMEOUT_MAX_SECONDS if first else budget,
                strict=strict,
                lenient=lenient,
            )
        except DaemonNotReadyError as exc:
            raise SandboxRequestError(
                409,
                {
                    "code": DAEMON_NOT_READY_CODE,
                    "message": str(exc),
                    "daemon": exc.name,
                    "state": exc.state,
                    "log_tail": exc.log_tail[-SERVICE_DAEMON_ERROR_LOG_TAIL_CHARS:],
                    "daemons": [
                        {"name": d.name, "state": d.state} for d in self.daemons.status(sandbox_id)
                    ],
                },
            ) from exc
        finally:
            self.calls.wait_end(sandbox_id)
        self.book.renew(sandbox_id)
        # A file tool leaves the news for the next command: its result has no room for a note.
        restarted = self.daemons.claim_restarted(sandbox_id) if claim else []
        return (budget if first else max(budget - waited, 1.0)), restarted or None

    async def _reap_then_restart_daemons(self, sandbox_id: str) -> bool:
        """Reap what a stopped command left, then restart the sandbox's daemons. True when they
        were restarted; False for a sandbox without daemons or one that could not be kept."""
        if not self.daemons.has(sandbox_id):
            return False
        try:
            if not await self._backend(sandbox_id).reap_after_stop():
                # The reaper left survivors: the sandbox was destroyed, and with it the daemons.
                await self.remove(sandbox_id)
                return False
            await self.daemons.restart_all(sandbox_id)
            return True
        except WorkspaceUnavailableError:
            await self.remove(sandbox_id)
        except Exception:  # noqa: BLE001 - the stop itself has succeeded
            logger.warning(
                "could not restart the daemons of sandbox %s after a stop",
                sandbox_id[:12],
                exc_info=True,
            )
        return False

    async def restart_daemons(self, sandbox_id: str) -> DaemonList:
        """Restart the sandbox's daemons on purpose (an administrator's action): the sandbox and
        its `/work` stay, the commands in flight keep running, and the next command waits for
        the daemons to be ready again. 409 for a sandbox without daemons."""
        summary, _lease = await self._live(sandbox_id)
        if ENVIRONMENT_LABEL_DAEMONS not in _labels(summary) or not self.daemons.has(sandbox_id):
            raise SandboxRequestError(409, "the sandbox has no daemons")
        await self.daemons.restart_all(sandbox_id)
        return await self.list_daemons(sandbox_id)

    def _adopted_generation_base(self, summary: Mapping[str, Any]) -> int:
        """Where an adopted sandbox's daemons' generation counts from: a fixed offset plus the
        seconds the sandbox has lived. It grows with every adoption (a second runner restart is
        later than the first), stays small, and is above any count of restarts a session reaches
        (a crash is at least a second apart)."""
        try:
            created = float(_labels(summary).get(ENVIRONMENT_LABEL_CREATED_AT, ""))
        except ValueError:
            created = self.book.clock()
        return WORKSPACE_DAEMON_ADOPTED_GENERATION_BASE + max(0, int(self.book.clock() - created))

    async def _adopt_workspace_daemons(self, sandbox_id: str, summary: Mapping[str, Any]) -> bool:
        """A workspace sandbox with daemons that a previous runner started: its `/work` is the
        session, so it is kept. What is left of its daemons goes (their uids are in its labels),
        and they start again with a generation above any they could have had, so the next
        command is told. False when any of that cannot be done (the caller removes the
        sandbox)."""
        labels = _labels(summary)
        if ENVIRONMENT_LABEL_DAEMON_STDIN in labels:
            # Its daemons were given secrets on their start stdin, which only the runner that
            # created the sandbox held: they must not start without them, so the sandbox ends
            # and the backend's next call starts a fresh session with the secrets.
            logger.info(
                "sandbox %s needs daemon stdin a restarted runner does not have; ending it",
                sandbox_id[:12],
            )
            return False
        try:
            count = int(labels[ENVIRONMENT_LABEL_DAEMONS])
            uids = [int(u) for u in labels[ENVIRONMENT_LABEL_DAEMON_UIDS].split(",")]
            definitions = [
                ServiceDaemon.model_validate_json(labels[f"{ENVIRONMENT_LABEL_DAEMON_PREFIX}{i}"])
                for i in range(count)
            ]
        except (KeyError, ValueError):
            return False
        if len(uids) != count or any(
            not SERVICE_DAEMON_UID_MIN <= uid <= SERVICE_DAEMON_UID_MAX for uid in uids
        ):
            return False
        taken: list[int] = []
        for uid in uids:
            if not self.daemons.uids.take(uid):
                self.daemons.unreserve(taken)
                return False
            taken.append(uid)
        backend = self._backend(sandbox_id)
        try:
            for uid in uids:
                await backend.kill_daemon_uid(uid)
        except Exception:  # noqa: BLE001 - a sandbox whose leftovers cannot be cleared goes
            logger.warning(
                "could not clear the daemons of sandbox %s", sandbox_id[:12], exc_info=True
            )
            self.daemons.unreserve(taken)
            return False
        self.daemons.start_workspace(
            sandbox_id,
            definitions,
            uids,
            backend,
            generation_base=self._adopted_generation_base(summary),
            told=False,
        )
        logger.info("sandbox %s adopted with %d daemon(s) restarted", sandbox_id[:12], count)
        return True

    # -- live views --

    async def _open_stream(
        self,
        backend: DockerWorkspaceBackend,
        sandbox_id: str,
        spec: StreamSpec,
        *,
        user: str | None,
        directory: str,
        scrub: Sequence[str] = (),
    ) -> tuple[StreamPump | None, CallStream | None]:
        """The channel of a call that may stream: its relay started (as *user*; None: the
        sandbox user) and the call's stream opened. `(None, None)` when it could not be made:
        the call then runs with no channel (and its response says so). Never raises for the
        channel's own sake."""
        pump = StreamPump(self.streams, sandbox_id)
        try:
            started = await pump.start(
                lambda on_data, on_eof: backend.open_stream_relay(
                    user=user, directory=directory, on_data=on_data, on_eof=on_eof
                )
            )
        except WorkspaceUnavailableError:
            return None, None  # the call itself finds the sandbox gone
        if not started:
            return None, None
        call_stream = pump.open_window(spec)
        if call_stream is None:
            await pump.stop()
            return None, None
        if scrub:
            call_stream.scrub = tuple(v for v in scrub if v)
        return pump, call_stream

    async def _close_stream(
        self, pump: StreamPump | None, call_stream: CallStream | None, *, stop: bool
    ) -> StreamSummary:
        """The call ended: what it streamed. *stop*: also stop the relay and remove its
        directory (a command of the shared sandbox user; a service call's uid cleanup does
        both)."""
        if pump is None or call_stream is None:
            return StreamSummary(channel="unavailable")
        try:
            summary = await pump.close_window()
        except WorkspaceUnavailableError:
            summary = None
        if stop:
            await pump.stop()
        return summary if summary is not None else StreamSummary(channel="unavailable")

    # -- service calls --

    def _drop_call_state(self, sandbox_id: str) -> None:
        self.streams.drop_sandbox(sandbox_id)
        # The sessions first: their uids go back to the pool with the sandbox.
        self.sessions.drop_sandbox(sandbox_id)
        self.daemons.drop(sandbox_id)
        self.calls.forget(sandbox_id)
        self.call_uids.forget_sandbox(sandbox_id)

    async def call(self, sandbox_id: str, request: CallRequest) -> CallResponse:
        """Run one call of a service's code as a fresh uid in its sandbox
        (module `service_calls`), and clean that uid out afterwards - on
        every exit. 410 when the sandbox is gone, 409 `busy` above its
        `max_concurrent_calls` (or with no uid free), 409 when the sandbox is
        not a service's. The payload (it carries the employee's credential)
        is never logged. The work runs as its own task, so a caller that
        goes away mid-call cannot skip the cleanup; the answer is returned
        the moment the run ends, while the task goes on cleaning (still
        holding the slot and the uid) - see `settle`."""
        summary, _lease = await self._live(sandbox_id)
        raw_limit = _labels(summary).get(ENVIRONMENT_LABEL_SERVICE_MAX_CALLS)
        if raw_limit is None or not raw_limit.isdigit() or int(raw_limit) < 1:
            raise SandboxRequestError(409, "the sandbox is not a service's sandbox")
        # A service saved before the memory floor existed may allow more calls than
        # the container's memory can give the floor each: the cap is clamped here, so
        # its calls neither lose their isolation nor stop working (they queue as
        # `busy` beyond the clamp).
        raw_memory = _labels(summary).get(ENVIRONMENT_LABEL_SERVICE_MEMORY_MIB)
        memory_mib = (
            int(raw_memory) if raw_memory and raw_memory.isdigit() else DEFAULT_SERVICE_MEMORY_MIB
        )
        limit = min(int(raw_limit), service_max_concurrent_calls_allowed(memory_mib))
        request = await self._wait_for_daemons(sandbox_id, summary, request)
        response = await self._call_admitted(
            sandbox_id, summary, request, limit=limit, memory_mib=memory_mib
        )
        if self.daemons.has(sandbox_id):
            response.daemons = [
                DaemonBrief(name=d.name, state=d.state) for d in self.daemons.status(sandbox_id)
            ]
        return response

    async def _wait_for_daemons(
        self, sandbox_id: str, summary: Mapping[str, Any], request: CallRequest
    ) -> CallRequest:
        """A sandbox with daemons runs no call until every daemon with a ready check is ready
        (but those the caller skips), bounded by each one's own timeout and the call's. 409
        `daemon_not_ready` naming the daemon, with the end of its log, when one is not. The call
        then runs with what is left of its own time. A sandbox that has daemons but no
        supervision here (its runner restarted: the supervision is in memory) is removed, 410:
        the caller's next call starts a fresh one. A sandbox without daemons: *request*, untouched,
        and no wait at all."""
        if ENVIRONMENT_LABEL_SERVICE_DAEMONS not in _labels(summary):
            return request
        if not self.daemons.has(sandbox_id):
            await self._remove(sandbox_id, reason="its daemons were lost", summary=summary)
            raise SandboxGoneError(sandbox_id)
        # The wait is the call's own activity (unlike the daemons'): the sandbox is busy while it
        # lasts, so the idle sweep never removes it from under the waiting call.
        self.book.renew(sandbox_id)
        self.calls.wait_begin(sandbox_id)
        try:
            waited = await self.daemons.wait_ready(
                sandbox_id, request.timeout_seconds, skip=request.skip_daemons or ()
            )
        except DaemonNotReadyError as exc:
            raise SandboxRequestError(
                409,
                {
                    "code": DAEMON_NOT_READY_CODE,
                    "message": str(exc),
                    "daemon": exc.name,
                    "state": exc.state,
                    "log_tail": exc.log_tail[-SERVICE_DAEMON_ERROR_LOG_TAIL_CHARS:],
                    "daemons": [
                        {"name": d.name, "state": d.state} for d in self.daemons.status(sandbox_id)
                    ],
                },
            ) from exc
        finally:
            self.calls.wait_end(sandbox_id)
        self.book.renew(sandbox_id)
        if waited <= 0:
            return request
        return request.model_copy(
            update={"timeout_seconds": max(request.timeout_seconds - waited, 1.0)}
        )

    async def _call_admitted(
        self,
        sandbox_id: str,
        summary: Mapping[str, Any],
        request: CallRequest,
        *,
        limit: int,
        memory_mib: int,
    ) -> CallResponse:
        # The threads per call the sandbox was made with; one made before the
        # setting existed has the default.
        raw_nproc = _labels(summary).get(ENVIRONMENT_LABEL_SERVICE_CALL_NPROC)
        nproc = int(raw_nproc) if raw_nproc and raw_nproc.isdigit() else DEFAULT_SERVICE_CALL_NPROC
        if request.session is not None:
            # A kept-open process. It holds one of the `limit` slots for its whole
            # life (the manager reserves it), so the memory shares below still add up.
            return await self.sessions.call(
                sandbox_id,
                summary,
                request,
                limit=limit,
                data_bytes=service_call_memory_bytes(limit, memory_mib),
                nproc=nproc,
                proxychains=_network_key(summary) is not None,
            )
        if not self.calls.reserve(sandbox_id, limit):
            raise SandboxRequestError(
                409,
                {"code": BUSY_CODE, "message": "the service is already running its calls limit"},
            )
        answer: asyncio.Future[CallResponse] = asyncio.get_running_loop().create_future()
        # Never "exception was never retrieved" for an answer nobody awaits.
        answer.add_done_callback(lambda f: f.cancelled() or f.exception())
        task = asyncio.ensure_future(
            self._run_call(
                sandbox_id,
                summary,
                request,
                answer,
                proxychains=_network_key(summary) is not None,
                data_bytes=service_call_memory_bytes(limit, memory_mib),
                nproc=nproc,
            )
        )
        self._call_tasks.add(task)

        def finished(done: asyncio.Task) -> None:
            self._call_tasks.discard(done)
            if answer.done():
                return
            if done.cancelled():
                answer.cancel()
            elif done.exception() is not None:
                answer.set_exception(done.exception())
            else:
                answer.set_result(done.result())

        task.add_done_callback(finished)
        return await asyncio.shield(answer)

    async def list_daemons(self, sandbox_id: str) -> DaemonList:
        """The sandbox's daemons: state, restarts, last exit code, log tail. Empty for a
        sandbox without any. Does not renew the lease: looking is not use."""
        await self._live(sandbox_id)
        return DaemonList(
            daemons=[
                DaemonInfo(
                    name=d.name,
                    state=d.state,
                    restart_count=d.restart_count,
                    last_exit_code=d.last_exit_code,
                    log_tail=d.log_tail,
                    generation=d.generation,
                )
                for d in self.daemons.status(sandbox_id)
            ]
        )

    async def list_sessions(self, sandbox_id: str) -> SessionList:
        """The kept-open processes of a service sandbox (their labels and times, never a
        credential). Does not renew the lease."""
        await self._live(sandbox_id)
        return SessionList(sessions=self.sessions.list(sandbox_id))

    async def end_session(self, sandbox_id: str, key: str) -> bool:
        """End one session (after its running request, if busy). False: no such session."""
        await self._live(sandbox_id)
        return await self.sessions.end(sandbox_id, key)

    async def sweep_sessions(self) -> int:
        """End the sessions past their idle or lifetime window (the runner calls this every
        `SANDBOX_SESSION_SWEEP_INTERVAL_SECONDS`)."""
        return await self.sessions.sweep()

    async def sweep_sessions_forever(self, interval: float) -> None:
        while True:
            try:
                await self.sweep_sessions()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the loop must keep running
                logger.warning("session sweep failed", exc_info=True)
            await asyncio.sleep(interval)

    async def settle(self) -> None:
        """Wait for every call's cleanup to finish (tests; the lifespan's shutdown,
        bounded)."""
        while self._call_tasks:
            await asyncio.wait(list(self._call_tasks))
            await asyncio.sleep(0)  # let the done callbacks drop them from the set

    async def _clean_uid(
        self, backend: DockerWorkspaceBackend, sandbox_id: str, summary: Mapping[str, Any]
    ) -> tuple[int | None, CallResponse | None]:
        """A free uid that is known clean in this sandbox, and from now on
        marked NOT clean until a cleanup after its call succeeds - so any path
        that misses that cleanup falls back to a first-use one. A uid's first
        use since the runner started is cleaned first (a runner restart can
        leave a process of a pool uid in a sandbox that survived it); one that
        cannot be cleaned is quarantined and the next is tried. `(None,
        response)` when that destroyed the sandbox."""
        for _ in range(SERVICE_CALL_CLEANUP_FAILURES_MAX):
            uid = self.call_uids.acquire()
            if uid is None:
                return None, None
            if self.calls.is_clean(sandbox_id, uid) or await backend.cleanup_uid(uid):
                self.calls.mark_dirty(sandbox_id, uid)
                return uid, None
            if await self._cleanup_failed(sandbox_id, summary, uid):
                return None, self._destroyed_response(0.0)
        return None, None

    @staticmethod
    def _destroyed_response(duration: float) -> CallResponse:
        return CallResponse(
            outcome="sandbox_destroyed",
            exit_code=None,
            stdout="",
            stderr="",
            duration_seconds=duration,
        )

    async def _run_call(
        self,
        sandbox_id: str,
        summary: Mapping[str, Any],
        request: CallRequest,
        answer: asyncio.Future[CallResponse],
        *,
        proxychains: bool,
        data_bytes: int,
        nproc: int,
    ) -> None:
        """The whole life of one call: a clean uid, the run (the answer is
        set the moment it ends), then the cleanup, with the slot and the uid
        held until it is done. The uid is released only after a successful
        cleanup; on any other exit (an unexpected error included) it is
        cleaned all the same, or quarantined."""
        started = time.monotonic()
        uid: int | None = None
        gone = False
        pump: StreamPump | None = None
        # True once the call has a uid and is going to run: a refusal before that (the 409 busy
        # the backend retries with the SAME call id) is not the call's end.
        ran = False
        try:
            backend = self._backend(sandbox_id)
            self.book.renew(sandbox_id)
            uid, destroyed = await self._clean_uid(backend, sandbox_id, summary)
            if destroyed is not None:
                answer.set_result(destroyed)
                return
            if uid is None:
                await self._live(sandbox_id)  # gone -> 410
                raise SandboxRequestError(
                    409, {"code": BUSY_CODE, "message": "no clean call identity is free"}
                )
            ran = True
            data_dir = has_service_data(summary)
            data_readonly = data_dir and data_readonly_mounted(summary)
            argv = build_call_argv(
                request.runtime,
                proxychains=proxychains,
                proxy_env=proxy_env_of(summary),
                run_commands=self._run_commands,
                nproc=nproc,
                data_bytes=data_bytes,
                data_dir=data_dir,
            )
            document = request.payload
            channel: dict[str, Any] = {}
            call_stream = None
            if request.stream is not None:
                directory = stream_directory(str(uid))
                pump, call_stream = await self._open_stream(
                    backend, sandbox_id, request.stream, user=f"{uid}:{uid}", directory=directory
                )
                if call_stream is not None:
                    assert pump is not None
                    document = {
                        **request.payload,
                        "stream": payload_stream(request.stream, pump.window_id),
                    }
                    channel = {"stream_env": stream_env(request.stream, directory)}
            payload = json.dumps(document, separators=(",", ":")).encode()
            try:
                run = await backend.run_call(
                    argv,
                    uid=uid,
                    payload=payload,
                    timeout=request.timeout_seconds,
                    # A call's own cap (its document and the files in it), not the
                    # exec cap an operator sets for environments.
                    max_output=SERVICE_CALL_OUTPUT_MAX_BYTES,
                    data_dir=data_dir,
                    data_readonly=data_readonly,
                    **channel,
                )
            except WorkspaceUnavailableError:
                # Lost during the call: it may have partly run.
                gone = True
                self._drop_call_state(sandbox_id)
                self.book.forget(sandbox_id)
                await self._close_network(summary)
                answer.set_result(self._destroyed_response(time.monotonic() - started))
                return
            except StdinHalfCloseUnsupportedError as exc:
                raise SandboxRequestError(503, str(exc)) from exc
            stream_summary = None
            if request.stream is not None:
                stream_summary = await self._close_stream(pump, call_stream, stop=False)
            if not answer.done():
                answer.set_result(
                    CallResponse(
                        outcome=run.outcome,  # type: ignore[arg-type]
                        exit_code=run.exit_code,
                        stdout=run.stdout,
                        stderr=run.stderr[-SERVICE_CALL_STDERR_MAX_BYTES:],
                        duration_seconds=time.monotonic() - started,
                        stream=stream_summary,
                    )
                )
        finally:
            if pump is not None:
                pump.abandon()  # its reader and window; the uid cleanup stops the relay itself
            if ran and request.stream is not None:
                self.streams.note_ended(sandbox_id, request.stream.call_id)
            # Shielded from a cancellation: the cleanup is not optional.
            await asyncio.shield(self._finish_call(sandbox_id, summary, uid, gone=gone))
            self.book.renew(sandbox_id)

    async def _finish_call(
        self, sandbox_id: str, summary: Mapping[str, Any], uid: int | None, *, gone: bool
    ) -> None:
        try:
            if uid is None:
                return
            if gone:
                self.call_uids.release(uid)
            elif await self._backend(sandbox_id).cleanup_uid(uid):
                self.calls.cleanup_succeeded(sandbox_id)
                self.calls.mark_clean(sandbox_id, uid)
                self.call_uids.release(uid)
            else:
                await self._cleanup_failed(sandbox_id, summary, uid)
        except Exception:  # noqa: BLE001 - the uid must not stay handed out
            logger.warning("finishing a call in sandbox %s failed", sandbox_id[:12], exc_info=True)
            if uid is not None:
                self.call_uids.quarantine(uid, sandbox_id)
        finally:
            self.calls.finish(sandbox_id)

    async def _sandbox_gone(self, sandbox_id: str) -> bool:
        """Whether the container is gone (a 404); any other answer or failure
        counts as still there, the cautious reading."""
        try:
            await self._docker().containers.get(sandbox_id)
        except DockerError as exc:
            return exc.status == 404
        except Exception:  # noqa: BLE001 - cannot tell: assume it is there
            return False
        return False

    async def _cleanup_failed(self, sandbox_id: str, summary: Mapping[str, Any], uid: int) -> bool:
        """The uid could not be cleaned: quarantine it for this sandbox's life;
        too many such failures in a row destroy the sandbox (fail closed).
        True when the sandbox was destroyed."""
        if await self._sandbox_gone(sandbox_id):
            # Deleted while its cleanup was pending (the backend may delete
            # right after the answer): nothing to quarantine under a dead id.
            self.call_uids.release(uid)
            self._drop_call_state(sandbox_id)
            return True
        self.call_uids.quarantine(uid, sandbox_id)
        failures = self.calls.cleanup_failed(sandbox_id)
        logger.warning(
            "cleanup of a call uid failed in sandbox %s (%d in a row)", sandbox_id[:12], failures
        )
        if failures < SERVICE_CALL_CLEANUP_FAILURES_MAX:
            return False
        try:
            await self._remove(sandbox_id, reason="call cleanup kept failing", summary=summary)
        except Exception:  # noqa: BLE001 - the next failure or the sweep retries
            logger.warning("could not destroy sandbox %s", sandbox_id[:12], exc_info=True)
            return False
        return True

    async def adopt_service_sandboxes(self) -> None:
        """At startup: a previous runner's calls may have left processes,
        files or IPC objects of pool uids in sandboxes that survived it, and a
        process counts toward its uid's host-wide process limit wherever it
        is. Clean exactly the pool uids found in each service sandbox; one
        that cannot be cleaned is quarantined.

        This runs in the lifespan BEFORE the runner serves, so its worst case
        is `SERVICE_CALL_CLEANUP_TOTAL_SECONDS` per leftover uid. Docker being
        unreachable (or a sandbox whose daemons were lost not removable) is not fatal: it is
        logged, `_adopted` stays False and the sweep retries it, and no sandbox with daemons is
        created meanwhile - the uids a surviving older sandbox's daemons run as are unknown, so
        a fresh pool could hand one out (two daemons of one uid share its host-wide process
        limit and could signal each other); the first-use cleanup of every uid covers
        correctness meanwhile. Sandboxes with a call in flight, and uids a
        live call holds, are left alone (a retry can run while serving)."""
        try:
            containers = await self._docker().containers.list(all="1", filters=_MANAGED_FILTER)
        except Exception:  # noqa: BLE001 - Docker down at start: the sweep retries
            logger.warning(
                "could not list sandboxes to clean call leftovers; will retry", exc_info=True
            )
            return
        lost_daemons_left = False
        for container in containers:
            summary = container_data(container)
            sandbox_id = container.id
            if (
                self._owns(summary)
                and ENVIRONMENT_LABEL_DAEMONS in _labels(summary)
                and ENVIRONMENT_LABEL_SERVICE_MAX_CALLS not in _labels(summary)
                and _running(summary)
                and not self.daemons.has(sandbox_id)
            ):
                # A workspace with daemons: its `/work` is the session, so it is kept.
                if not await self._adopt_workspace_daemons(sandbox_id, summary):
                    try:
                        await self._remove(
                            sandbox_id, reason="its daemons were lost", summary=summary
                        )
                    except Exception:  # noqa: BLE001 - the sweep and the next call retry
                        lost_daemons_left = True
                        logger.warning(
                            "could not remove sandbox %s with lost daemons",
                            sandbox_id[:12],
                            exc_info=True,
                        )
                continue
            if (
                not self._owns(summary)
                or ENVIRONMENT_LABEL_SERVICE_MAX_CALLS not in _labels(summary)
                or not _running(summary)
                or self.calls.busy(sandbox_id)
            ):
                continue
            if ENVIRONMENT_LABEL_SERVICE_DAEMONS in _labels(summary) and not self.daemons.has(
                sandbox_id
            ):
                # Its daemons were run by a runner that is gone, and nothing supervises them
                # now (their output, their restarts): the safe, simple answer is to remove the
                # sandbox. The caller's next call starts a fresh one.
                try:
                    await self._remove(sandbox_id, reason="its daemons were lost", summary=summary)
                except Exception:  # noqa: BLE001 - the sweep and the next call retry
                    # Its daemons may still run as uids this runner's fresh pool would hand out:
                    # no sandbox with daemons is created until it is gone (see `create`).
                    lost_daemons_left = True
                    logger.warning(
                        "could not remove sandbox %s with lost daemons",
                        sandbox_id[:12],
                        exc_info=True,
                    )
                continue
            try:
                backend = self._backend(sandbox_id)
                for uid in await backend.pool_uids_in_use():
                    # Claim the uid for the length of its cleanup: one a live
                    # call holds (or a quarantine keeps) is not ours to touch.
                    if not self.call_uids.take(uid):
                        continue
                    cleaned = False
                    try:
                        cleaned = await backend.cleanup_uid(uid)
                    finally:
                        if cleaned:
                            self.calls.mark_clean(sandbox_id, uid)
                            self.call_uids.release(uid)
                        else:
                            logger.warning(
                                "a leftover call uid in sandbox %s could not be cleaned",
                                sandbox_id[:12],
                            )
                            self.call_uids.quarantine(uid, sandbox_id)
            except Exception:  # noqa: BLE001 - one sandbox must not stop the rest
                logger.warning(
                    "could not clean leftovers of sandbox %s", sandbox_id[:12], exc_info=True
                )
        self._adopted = not lost_daemons_left

    async def _work_path(self, backend: DockerWorkspaceBackend, path: str) -> str:
        """*path* (relative to `/work`, or absolute inside it), confined to
        `/work` after following every symlink."""
        if not path or "\x00" in path:
            raise SandboxRequestError(422, "a file path is required")
        root = await backend.working_dir()
        joined = posixpath.normpath(posixpath.join(root, path))
        real = await Workspace(backend).realpath(joined)
        for candidate in (joined, real):
            if not candidate.startswith(root.rstrip("/") + "/"):
                raise SandboxRequestError(422, f"the path must be a file under {root}")
        return real

    async def _file_op(self, sandbox_id: str, operation) -> Any:
        summary, _lease = await self._live(sandbox_id)
        self.book.renew(sandbox_id)
        await self._daemon_gate(
            sandbox_id,
            summary,
            WORKSPACE_DAEMON_FILE_WAIT_SECONDS,
            strict=False,
            lenient=True,
            claim=False,
        )
        backend = self._backend(sandbox_id)
        try:
            async with asyncio.timeout(ENVIRONMENT_FILE_OP_TIMEOUT_SECONDS):
                return await operation(backend)
        except TimeoutError as exc:
            raise SandboxRequestError(
                504, f"the file operation took longer than {ENVIRONMENT_FILE_OP_TIMEOUT_SECONDS}s"
            ) from exc
        except WorkspaceFileTooLargeError as exc:
            raise SandboxRequestError(
                413, f"the file is larger than {ENVIRONMENT_FILE_MAX_BYTES} bytes"
            ) from exc
        except WorkspaceUnavailableError as exc:
            self.book.forget(sandbox_id)
            raise SandboxGoneError(sandbox_id) from exc
        except FileNotFoundError as exc:
            raise SandboxRequestError(404, "no such file") from exc
        except IsADirectoryError as exc:
            raise SandboxRequestError(409, "the path is a directory") from exc
        except NotADirectoryError as exc:
            raise SandboxRequestError(409, "a parent of the path is not a directory") from exc
        except PermissionError as exc:
            raise SandboxRequestError(403, "permission denied") from exc
        except OSError as exc:
            raise SandboxRequestError(409, "not a regular file") from exc
        finally:
            self.book.renew(sandbox_id)

    async def read_file(self, sandbox_id: str, path: str) -> bytes:
        async def read(backend: DockerWorkspaceBackend) -> bytes:
            # Bounded while reading — never a stat first and a read after.
            target = await self._work_path(backend, path)
            return await backend.read_bytes_bounded(target, ENVIRONMENT_FILE_MAX_BYTES)

        return await self._file_op(sandbox_id, read)

    async def list_files(self, sandbox_id: str, path: str) -> FileListResponse:
        """The regular files directly in directory *path* (confined to `/work`
        after following symlinks): no subdirectories, no symlinks, at most
        `SANDBOX_FILE_LIST_MAX_ENTRIES`. A missing directory is a 404."""

        async def listing(backend: DockerWorkspaceBackend) -> FileListResponse:
            target = await self._work_path(backend, path)
            entries, truncated = await backend.list_regular_files(
                target, SANDBOX_FILE_LIST_MAX_ENTRIES
            )
            return FileListResponse(
                path=target,
                entries=[FileListEntry(name=n, size=sz, mtime=mt) for n, sz, mt in entries],
                truncated=truncated,
            )

        return await self._file_op(sandbox_id, listing)

    async def write_file(
        self, sandbox_id: str, path: str, data: bytes, *, mode: str | None = None
    ) -> None:
        """*mode*: ``"444"`` or ``"555"``, the permissions of the written file (None: the
        umask's). Only a service's helper files ask for one."""
        if len(data) > ENVIRONMENT_FILE_MAX_BYTES:
            raise SandboxRequestError(
                413, f"the file is larger than {ENVIRONMENT_FILE_MAX_BYTES} bytes"
            )
        if mode is not None and mode not in ("444", "555"):
            raise SandboxRequestError(422, "mode is 444 or 555")

        async def write(backend: DockerWorkspaceBackend) -> None:
            await backend.write_bytes(await self._work_path(backend, path), data, mode=mode)

        await self._file_op(sandbox_id, write)

    async def remove(self, sandbox_id: str) -> bool:
        """Remove a CollHive sandbox; False when it was already gone."""
        try:
            container = await self._docker().containers.get(sandbox_id)
        except DockerError as exc:
            if exc.status == 404:
                self.book.forget(sandbox_id)
                self._drop_call_state(sandbox_id)
                return False
            raise
        summary = container_data(container)
        if _labels(summary).get(ENVIRONMENT_LABEL_MANAGED) != "true" or not self._owns(summary):
            return False
        return await self._remove(sandbox_id, reason="removed on request", summary=summary)

    async def _close_network(self, summary: Mapping[str, Any]) -> None:
        key = _network_key(summary)
        if key is not None:
            await self.networks.close(key)

    async def _remove(self, sandbox_id: str, *, reason: str, summary: Mapping[str, Any]) -> bool:
        """Remove the container, then its network (if it has one). A network
        that cannot go yet (a removal still in progress) is the sweep's. The daemons are stopped
        first (SIGTERM, a short grace, SIGKILL): the container's removal would kill them anyway."""
        self.book.forget(sandbox_id)
        await self.daemons.stop(sandbox_id)
        try:
            await self._docker().containers.container(sandbox_id).delete(force=True, v=True)
        except DockerError as exc:
            if exc.status == 404:
                self._drop_call_state(sandbox_id)
                await self._close_network(summary)
                return False
            if exc.status == 409:  # "removal already in progress": it is going
                self._drop_call_state(sandbox_id)
                logger.info("sandbox %s is already being removed", sandbox_id[:12])
                return False
            raise  # still there: its call state stays with it
        self._drop_call_state(sandbox_id)
        logger.info("sandbox %s removed (%s)", sandbox_id[:12], reason)
        await self._close_network(summary)
        return True

    async def build_image(self, request: BuildImageRequest) -> BuildImageResponse:
        """Build an environment's image (`backend.sandbox_runner.images`).
        Synchronous: the answer comes when the build has finished."""
        return await build_image(self._docker(), request, superseded=self.superseded_images)

    async def remove_image(self, tag: str) -> None:
        if not _IMAGE_TAG.fullmatch(tag):
            raise SandboxRequestError(
                422, f"only {ENVIRONMENT_IMAGE_REPOSITORY}/<environment>:<hash> images"
            )
        docker = self._docker()
        try:
            image = await docker.images.inspect(tag)
        except DockerError as exc:
            if exc.status == 404:
                raise SandboxRequestError(404, "no such image") from exc
            raise
        in_use = {container_data(c).get("ImageID") for c in await docker.containers.list(all="1")}
        if image.get("Id") in in_use:
            raise SandboxRequestError(409, "the image is in use by a container")
        await docker.images.delete(tag)

    async def remove_service_data(self, service_id: str) -> ServiceDataRemoved:
        """Remove a deleted service's data volume (`DELETE /service-data/{service_id}`):
        `removed` is whether this runner had one. Only that one volume, only when it is this
        runner's and labelled for that service. A volume a container still has mounted is
        refused by Docker (409): the service's sandboxes go first. No sweep calls this."""
        try:
            async with self._data_locks.setdefault(service_id, asyncio.Lock()):
                removed = await remove_service_data(
                    self._docker(), service_id=service_id, runner_id=self.runner_id
                )
        except ServiceDataError as exc:
            raise SandboxRequestError(exc.status, str(exc)) from exc
        self.data_usage.forget(service_id)
        return ServiceDataRemoved(removed=removed)

    async def service_data(self) -> ServiceDataList:
        """`GET /service-data`: this runner's data volumes with usage, limit and lock state."""
        sandboxes = [
            summary
            for container in await self._docker().containers.list(
                all="1", filters=_MANAGED_FILTER_DATA
            )
            if self._owns(summary := container_data(container)) and _running(summary)
        ]
        try:
            return await list_service_data(
                self._docker(), self.runner_id, self.data_usage, sandboxes
            )
        except ServiceDataError as exc:
            raise SandboxRequestError(exc.status, str(exc)) from exc

    async def sweep_service_data(self, summaries: list[Mapping[str, Any]]) -> list[str]:
        """Measure the volumes and recycle each running sandbox whose data-folder mode no longer
        matches its volume: over its limit but read-write (lock it), or under it but read-only
        (unlock it). *summaries* are this runner's managed sandboxes the sweep listed. The
        removal is the ordinary one (`_remove`): in-flight calls of it end with the sandbox, and
        the next call creates one with the right mode. A volume that could not be measured is
        left as it is. Returns the removed sandbox ids."""
        mine = [
            s
            for s in summaries
            if self._owns(s) and _running(s) and has_service_data(s) and data_limit_mb(s)
        ]
        if not mine:
            volumes = await self._docker().volumes.list(filters=json.loads(_MANAGED_FILTER_DATA))
            if not (volumes or {}).get("Volumes"):
                return []
        usage = await self.data_usage.measure(self._docker(), self.runner_id)
        removed: list[str] = []
        for summary in mine:
            service_id = _labels(summary)[SERVICE_DATA_LABEL_SERVICE_ID]
            limit = data_limit_mb(summary)
            assert limit is not None
            self.data_usage.limits[service_id] = limit
            used = usage.get(service_id)
            if used is None:
                continue
            if over_limit(used, limit) == data_readonly_mounted(summary):
                continue
            locking = not data_readonly_mounted(summary)
            if locking and data_unlocked(summary) and self.calls.in_flight(summary["Id"]) > 0:
                # A hook call's writable sandbox of a full folder is locked again only once it
                # is idle: removing it now would end the call that is deleting the data.
                continue
            try:
                if await self._remove(
                    summary["Id"],
                    reason=(
                        "its data folder is full: next call mounts it read-only"
                        if locking
                        else "its data folder is under its limit again: next call mounts it "
                        "read-write"
                    ),
                    summary=summary,
                ):
                    removed.append(summary["Id"])
            except Exception:  # noqa: BLE001 - one bad container must not stop the sweep
                logger.warning(
                    "could not recycle sandbox %s for its data folder's lock state",
                    str(summary.get("Id"))[:12],
                    exc_info=True,
                )
        return removed

    async def remove_environment_images(self, environment_id: str) -> EnvironmentImagesRemoved:
        """Remove every image of a deleted environment: the
        images Docker lists under BOTH labels `collhive.managed=true` and
        `collhive.environment_id=<environment_id>` — an image without them is
        never touched. Of such an image, only its own
        `collhive-env/<environment_id>:*` tags are removed (an image built FROM
        one inherits the labels under another name: it keeps that name), or,
        when it is untagged, the image itself if this runner recorded it as
        superseded by a rebuild. An image a container still uses is counted
        in `in_use` and left for the prune; the container itself (a sandbox)
        goes by its lease, never here. `removed` counts only images gone
        from the host afterwards: one that another name or a child image
        still holds loses our tags but is not counted. Idempotent: nothing
        left is `0, 0`."""
        docker = self._docker()
        images = await docker.images.list(
            filters={
                "label": [
                    f"{ENVIRONMENT_LABEL_MANAGED}=true",
                    f"{ENVIRONMENT_LABEL_ENVIRONMENT_ID}={environment_id}",
                ]
            }
        )
        prefix = image_tag(environment_id, "")  # `collhive-env/<id>:`
        in_use = {container_data(c).get("ImageID") for c in await docker.containers.list(all="1")}
        removed = held = untagged = 0
        for image in images:
            image_id = image.get("Id")
            tags = [t for t in image.get("RepoTags") or [] if t != "<none>:<none>"]
            ours = [t for t in tags if t.startswith(prefix)]
            superseded = not tags and image_id in self.superseded_images
            if not image_id or not (ours or superseded):
                continue
            if image_id in in_use:
                held += 1
                continue
            try:
                for ref in ours or [image_id]:
                    await docker.images.delete(ref)
            except DockerError as exc:
                if exc.status == 409:  # a container started from it meanwhile
                    held += 1
                elif exc.status != 404:  # 404: gone meanwhile
                    logger.warning(
                        "could not remove image %s of deleted environment %s (%s); the prune "
                        "is the backstop",
                        image_id[:19],
                        environment_id,
                        exc,
                    )
                continue
            # Count only images actually gone: removing our tags leaves an
            # image another name (or a child image) still holds — untagged,
            # not removed.
            try:
                await docker.images.inspect(image_id)
            except DockerError as exc:
                if exc.status != 404:
                    logger.warning(
                        "could not check image %s of deleted environment %s (%s)",
                        image_id[:19],
                        environment_id,
                        exc,
                    )
                    continue
                self.superseded_images.discard(image_id)
                removed += 1
            else:
                untagged += 1
        logger.info(
            "removed %d image(s) of deleted environment %s (%d still in use, %d untagged but "
            "kept by another name or a child image)",
            removed,
            environment_id,
            held,
            untagged,
        )
        return EnvironmentImagesRemoved(removed=removed, in_use=held)

    # -- the sweep --

    async def sweep(self) -> list[str]:
        """Remove every CollHive sandbox past its lease or max lifetime (or
        stopped past the create grace, or with no valid lease), then prune
        unused images. One sandbox (or image) that cannot be removed is
        logged and skipped; it never stops the rest. Returns the removed
        sandbox ids."""
        removed = []
        survivors: list[Mapping[str, Any]] = []
        now = self.book.clock()
        if not self._adopted:
            await self.adopt_service_sandboxes()
        for container in await self._docker().containers.list(all="1", filters=_MANAGED_FILTER):
            summary = container_data(container)
            if not self._owns(summary):
                # Another runner's sandbox on this daemon: never touched before
                # its own absolute deadline (see `_sweep_foreign`).
                if await self._sweep_foreign(container.id, summary, now):
                    removed.append(container.id)
                continue
            lease = lease_from_labels(_labels(summary))
            if not _running(summary):
                # A create in progress is `created` until its start returns:
                # leave a young one alone (an exited one goes at once).
                if (
                    _status(summary) == "created"
                    and lease is not None
                    and now - lease.created_at < SANDBOX_CREATE_GRACE_SECONDS
                ):
                    continue
            elif not self.book.expired(container.id, lease, busy=self.calls.busy(container.id)):
                survivors.append(summary)
                continue
            try:
                if await self._remove(container.id, reason="lease sweep", summary=summary):
                    removed.append(container.id)
            except Exception:  # noqa: BLE001 - one bad container must not stop the sweep
                logger.warning(
                    "lease sweep could not remove sandbox %s; continuing",
                    container.id[:12],
                    exc_info=True,
                )
        try:
            await self.sweep_networks()
        except Exception:  # noqa: BLE001 - the listing itself failed; next sweep retries
            logger.warning("sandbox network sweep failed; retrying next sweep", exc_info=True)
        try:
            await self.prune_images()
        except Exception:  # noqa: BLE001 - the listing itself failed; next sweep retries
            logger.warning("image prune failed; retrying next sweep", exc_info=True)
        try:
            removed += await self.sweep_service_data(survivors)
        except Exception:  # noqa: BLE001 - measuring is best effort; the next sweep retries
            logger.warning("service data measurement failed; retrying next sweep", exc_info=True)
        return removed

    async def _sweep_foreign(self, sandbox_id: str, summary: Mapping[str, Any], now: float) -> bool:
        """The max-lifetime rule for a sandbox another runner owns: its labels
        carry an absolute deadline (created + max lifetime), so its owner would
        have removed it by then anyway - a runner whose id changed (or was
        mistyped) leaves its sandboxes foreign to itself, and they must not
        live, and keep their internet access, forever. Before the deadline, or
        with no readable lease labels, nothing is touched. True when removed."""
        lease = lease_from_labels(_labels(summary))
        if lease is None:
            if sandbox_id not in self._foreign_unreadable:
                self._foreign_unreadable.add(sandbox_id)
                logger.info(
                    "not touching sandbox %s of runner %r: its lease labels are unreadable",
                    sandbox_id[:12],
                    _labels(summary).get(ENVIRONMENT_LABEL_RUNNER_ID, DEFAULT_SANDBOX_RUNNER_ID),
                )
            return False
        if now < lease.deadline:
            return False
        try:
            return await self._remove(
                sandbox_id, reason="foreign sandbox past its deadline", summary=summary
            )
        except Exception:  # noqa: BLE001 - one bad container must not stop the sweep
            logger.warning("could not remove foreign sandbox %s", sandbox_id[:12], exc_info=True)
            return False

    async def _warn_foreign(
        self, containers: list[Mapping[str, Any]], networks: list[Mapping[str, Any]]
    ) -> None:
        """At startup (the first sweep) and then at most once per
        `SANDBOX_RUNNER_FOREIGN_WARN_INTERVAL_SECONDS`: one WARNING when
        managed sandboxes or networks exist that another runner id owns."""
        now = self.book.clock()
        if (
            self._foreign_warned_at is not None
            and now - self._foreign_warned_at < SANDBOX_RUNNER_FOREIGN_WARN_INTERVAL_SECONDS
        ):
            return
        counts: dict[str, list[int]] = {}
        for index, group in enumerate((containers, networks)):
            for item in group:
                owner = _labels(item).get(ENVIRONMENT_LABEL_RUNNER_ID) or DEFAULT_SANDBOX_RUNNER_ID
                counts.setdefault(owner, [0, 0])[index] += 1
        if not counts:
            return
        self._foreign_warned_at = now
        listing = ", ".join(
            f"{owner!r}: {n[0]} sandbox(es), {n[1]} network(s)"
            for owner, n in sorted(counts.items())
        )
        logger.warning(
            "this sandbox runner is %r, and the Docker daemon holds sandboxes it does not own "
            "(%s). If these were this runner under another SANDBOX_RUNNER_ID, they are orphaned: "
            "nothing here manages them until their max lifetime, when any runner removes them.",
            self.runner_id,
            listing,
        )

    async def sweep_networks(self) -> list[str]:
        """Remove sandbox networks no CollHive container names any more (their
        sandbox was removed by a path that could not take the network along:
        a runner crash, a removal still in progress, Docker down), and
        re-attach the current egress proxy to every live sandbox network that
        lost it (a recreated proxy container). Networks are listed BEFORE
        containers. Returns the keys of the networks removed."""
        # The egress rules file first: rebuilt in full from the live networks,
        # so a restart or a lost file heals before anything else.
        await self.networks.refresh_rules()
        networks = await self.networks.list_networks()
        foreign_networks = await self.networks.list_foreign_networks()
        summaries = [
            container_data(c)
            for c in await self._docker().containers.list(all="1", filters=_MANAGED_FILTER)
        ]
        await self._warn_foreign([s for s in summaries if not self._owns(s)], foreign_networks)
        referenced = {
            key
            for summary in summaries
            if self._owns(summary) and (key := _network_key(summary)) is not None
        }
        # A foreign network is closed once its sandbox is gone (the owner's own
        # sweep, or the deadline rule above, removed it) - never while a
        # foreign sandbox that is not yet past its deadline still names it.
        now = self.book.clock()
        foreign_referenced = set()
        for summary in summaries:
            if self._owns(summary) or (key := _network_key(summary)) is None:
                continue
            lease = lease_from_labels(_labels(summary))
            if lease is None or now < lease.deadline:
                foreign_referenced.add(key)
        removed = await self.networks.sweep_orphans(networks, referenced)
        removed += await self.networks.sweep_orphans(foreign_networks, foreign_referenced)
        if removed:
            logger.info("network sweep removed %d orphaned sandbox network(s)", len(removed))
        await self.networks.reattach_proxy(networks, referenced)
        return removed

    async def list_images(self) -> list[str]:
        """Every `collhive-env/...` tag on the host (`GET /images`): what the
        orchestrator reconciles `image_status` against."""
        images = await self._docker().images.list(
            filters={"reference": [f"{ENVIRONMENT_IMAGE_REPOSITORY}/*"]}
        )
        return sorted(
            tag
            for image in images
            for tag in image.get("RepoTags") or []
            if tag.startswith(f"{ENVIRONMENT_IMAGE_REPOSITORY}/")
        )

    async def prune_images(self) -> list[str]:
        """Remove environment images no container used for the prune age:
        `collhive-env/*`-tagged ones, and the dangling ones this runner
        recorded as superseded by a rebuild (`superseded_images`)."""
        docker = self._docker()
        in_use = {container_data(c).get("ImageID") for c in await docker.containers.list(all="1")}
        pruned = []
        tagged = await docker.images.list(
            filters={"reference": [f"{ENVIRONMENT_IMAGE_REPOSITORY}/*"]}
        )
        dangling = (
            await docker.images.list(filters={"dangling": ["true"]})
            if self.superseded_images
            else []
        )
        for image in [*tagged, *dangling]:
            image_id = image.get("Id")
            tags = [t for t in image.get("RepoTags") or [] if t != "<none>:<none>"]
            ours = any(t.startswith(f"{ENVIRONMENT_IMAGE_REPOSITORY}/") for t in tags) or (
                not tags and image_id in self.superseded_images
            )
            if not image_id or not ours:
                continue
            if self.protected_tags.intersection(tags):
                self.book.image_in_use(image_id)  # kept: counts as used now
                continue
            if image_id in in_use:
                self.book.image_in_use(image_id)
                continue
            created = float(image.get("Created") or 0)
            if self.book.image_prunable(
                image_id, created, ENVIRONMENT_IMAGE_PRUNE_AFTER_DAYS * _DAY_SECONDS
            ):
                try:
                    await docker.images.delete(image_id)
                except DockerError as exc:
                    if exc.status not in (404, 409):
                        logger.warning(
                            "could not prune image %s (%s); continuing", image_id[:19], exc
                        )
                    continue
                except Exception:  # noqa: BLE001 - one bad image must not stop the prune
                    logger.warning(
                        "could not prune image %s; continuing", image_id[:19], exc_info=True
                    )
                    continue
                logger.info("pruned unused image %s (%s)", image_id[:19], ", ".join(tags))
                self.superseded_images.discard(image_id)
                pruned.append(image_id)
        pruned.extend(await self._prune_files_stage_images())
        return pruned

    async def _prune_files_stage_images(self) -> list[str]:
        """Remove the untagged images of a pinned-files fetch stage older than an
        hour: a build removes its own right after, so these are what a crashed runner left,
        each holding downloads. Found by the stage's label, never by name."""
        docker = self._docker()
        found = await docker.images.list(
            filters={"label": [ENVIRONMENT_LABEL_FILES_STAGE], "dangling": ["true"]}
        )
        cutoff = self.book.clock() - ENVIRONMENT_BUILD_FILES_STAGE_MAX_AGE_SECONDS
        removed = []
        # The newest first: removing the last image of a stage removes its untagged parents.
        for image in sorted(found, key=lambda i: float(i.get("Created") or 0), reverse=True):
            image_id = image.get("Id")
            if not image_id or float(image.get("Created") or 0) > cutoff:
                continue
            try:
                await docker.images.delete(image_id)
            except DockerError as exc:
                if exc.status not in (404, 409):
                    logger.warning("could not remove the files stage image: %s", exc)
                continue
            logger.info("removed a files stage image left by an earlier build (%s)", image_id[:19])
            removed.append(image_id)
        return removed

    async def sweep_forever(self, interval: float) -> None:
        """Sweep now (startup), then every *interval* seconds, until cancelled.
        A failed sweep (Docker down) is logged and retried next interval."""
        while True:
            try:
                removed = await self.sweep()
                if removed:
                    logger.info("lease sweep removed %d sandbox(es)", len(removed))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the safety net must keep running
                logger.warning("lease sweep failed; retrying in %.0fs", interval, exc_info=True)
            await asyncio.sleep(interval)
