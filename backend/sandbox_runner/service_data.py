"""A service's persistent data folder on the runner: one named Docker volume per service.

The volume is named from the SERVICE's id (never a version's), so every published version, every
recreated container and every runner restart reuses the same data; it is never shared between
services. It carries the labels `collhive.managed=true`, the runner's id and the service's id.
Nothing in the runner's sweeps removes it: a container's removal passes `v=True`, which only
removes ANONYMOUS volumes, and the image prune never looks at volumes. It goes only through
`remove_service_data` (the deleted service's `DELETE /service-data/{service_id}`).

**Who may write in it.** Every call of a service runs as its own pool uid, so the files one call
writes must be readable and writable by the next call under another uid. The folder's root is
owned by the sandbox user and the group `SERVICE_DATA_GID`, mode `2770` (setgid: what a call
creates there gets that group; no access for others); each call and process session holds that
gid as a supplementary group (`HostConfig.GroupAdd`, which Docker applies to every exec that
names a user: moby `daemon/oci_linux.go::getUser`, called from `execSetPlatformOpt`) and runs with
umask 007 (`service_calls._MAKE_TMPDIR`), so its files are group-writable.

**Why a one-shot init container sets that up** (and not Docker's copy-up of the image's
mount point, or anything in the hardened container): the hardened container is non-root with every
capability dropped, so it cannot chown. Copy-up would need `/data` in the image with that owner
and mode, i.e. a change of every service image already built, and it silently leaves the volume
`root:root 0755` (unusable by the calls) for an image without it. The init container is the
narrowest thing that works with any image: it runs a fixed command (nothing of the service's),
from the service's own image (already on the host, no second image to pull), as root with ONLY the
capability that command needs (`CHOWN`), no network, a read-only root filesystem, a
tiny memory and pids limit, and the volume as the only mount; it changes the ROOT of the volume
only (never recursive) and is removed when it ends. It runs each time a service sandbox is
created, so a volume left half set up by a crash heals itself.

**Size limit: measure and lock.** The backend sends `size_mb` with every sandbox create; the
runner measures its volumes on its sweep (`ServiceDataUsage.measure`) and, when a volume is over
its limit, the folder becomes READ-ONLY for calls. Docker cannot remount a running container's
volume, so "locked" is a property of the sandbox: it is created with `ReadOnly: true` when the
volume is over the limit at that moment, and a running sandbox whose state no longer matches
(over the limit but read-write, or under it but read-only) is removed by the sweep, so its next
call creates one that does. Calls of a locked service still run: writes to `/data` fail with
EROFS (the service's own error) and `COLLHIVE_DATA_READONLY=1` tells its code.

Why no stored lock flag: a lock is a pure function of (measured bytes, limit), both
recomputable after a runner restart (the first sweep measures again; the limit is on the
sandbox's `collhive.service_data_size_mb` label, and every create carries it), so nothing
survives that needs to; a Docker volume's labels are immutable, and the runner has no database.
The mount mode itself is what survives, in the sandbox's `collhive.service_data_readonly` label.

**Why `GET /system/df?type=volume`** measures: it needs no host path, no root and no container
(a measuring container per volume per sweep would cost a create/start/remove each, plus an image
that is not always on the host). The daemon walks each local volume itself and reports
`UsageData.Size` in bytes of allocated disk. Its cost is a walk of every volume on the host
(not only CollHive's), so the call is bounded by `SERVICE_DATA_MEASURE_TIMEOUT_SECONDS`; a timeout
or an error keeps the previous numbers (listed with their `measured_at`) and tries again at the
next sweep. A size of -1 or none is "not measured", never zero.

**What Docker cannot give a named volume**: `nosuid`, `nodev` and `noexec` mount flags. A
`Type: volume` mount takes none (they exist for tmpfs and, through the local driver's `o=bind`,
only for a host path CollHive must not name). The container's own hardening makes the first two
moot (`no-new-privileges`, every capability dropped, Docker's device cgroup); `noexec` is not
available, and the service's own code is run from `/work` and `/tmp` (both exec) anyway.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from backend.constants import (
    ENVIRONMENT_CONTAINER_UID,
    ENVIRONMENT_LABEL_MANAGED,
    SERVICE_DATA_DIR,
    SERVICE_DATA_GID,
    SERVICE_DATA_LABEL_READONLY,
    SERVICE_DATA_LABEL_SERVICE_ID,
    SERVICE_DATA_LABEL_SIZE_MB,
    SERVICE_DATA_LABEL_UNLOCKED,
    SERVICE_DATA_MEASURE_MAX_AGE_SECONDS,
    SERVICE_DATA_MEASURE_TIMEOUT_SECONDS,
)
from backend.sandbox_runner.config import runner_owns
from backend.sandbox_runner.docker_backend import (
    DockerError,
    DockerUnavailableError,
    service_data_labels,
    service_data_mount,
    service_data_volume_name,
)
from backend.sandbox_runner.schemas import ServiceDataList, ServiceDataVolume

logger = logging.getLogger(__name__)

# The init container: what it runs, and how long it may take.
_INIT_SECONDS = 60.0
_INIT_MEMORY_BYTES = 64 * 1024 * 1024
_INIT_PIDS = 32
# Three steps, all with CAP_CHOWN alone: (1) group the root to the service group (the process is
# in it); it is root's own directory, so (2) `chmod` needs no CAP_FOWNER, and the setgid bit
# survives without CAP_FSETID because the group is the exec's own gid (`User: 0:<gid>`); (3) give
# the sandbox user the owner (chown does not clear setgid on a directory).
INIT_SCRIPT = (
    f"chown 0:{SERVICE_DATA_GID} {SERVICE_DATA_DIR} "
    f"&& chmod 2770 {SERVICE_DATA_DIR} "
    f"&& chown {ENVIRONMENT_CONTAINER_UID} {SERVICE_DATA_DIR}"
)


class ServiceDataError(Exception):
    """The data folder could not be made ready or removed. `status` is the HTTP answer."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def has_service_data(summary: Mapping[str, Any]) -> bool:
    """Whether the sandbox (a container list summary or an inspect) was created with a
    persistent data folder: it carries the service's id label."""
    labels = summary.get("Labels") or (summary.get("Config") or {}).get("Labels") or {}
    return bool(labels.get(SERVICE_DATA_LABEL_SERVICE_ID))


def _labels_of(summary: Mapping[str, Any]) -> Mapping[str, str]:
    return summary.get("Labels") or (summary.get("Config") or {}).get("Labels") or {}


def data_readonly_mounted(summary: Mapping[str, Any]) -> bool:
    """Whether the sandbox was created with its data folder mounted READ-ONLY (it was full)."""
    return _labels_of(summary).get(SERVICE_DATA_LABEL_READONLY) == "1"


def data_unlocked(summary: Mapping[str, Any]) -> bool:
    """Whether the sandbox was created with its folder writable although it may be full (a
    `forget_user` hook call's sandbox)."""
    return _labels_of(summary).get(SERVICE_DATA_LABEL_UNLOCKED) == "1"


def data_limit_mb(summary: Mapping[str, Any]) -> int | None:
    """The size limit (MB) the sandbox was created under, None when it has no valid label."""
    raw = _labels_of(summary).get(SERVICE_DATA_LABEL_SIZE_MB)
    try:
        value = int(raw) if raw is not None else None
    except ValueError:
        return None
    return value if value is not None and value > 0 else None


def over_limit(used_bytes: int, limit_mb: int) -> bool:
    """The lock decision: the volume holds more than the limit allows."""
    return used_bytes > limit_mb * 1024 * 1024


def parse_volume_usage(df: Mapping[str, Any], runner_id: str) -> dict[str, int]:
    """The bytes each of THIS runner's service-data volumes holds, from `GET /system/df`:
    `{service_id: bytes}`. A volume not managed by CollHive, not labelled for a service, of
    another runner, or whose `UsageData.Size` is missing or -1 (not computed) is left out."""
    found: dict[str, int] = {}
    for volume in df.get("Volumes") or []:
        if not isinstance(volume, Mapping):
            continue
        labels = volume.get("Labels") or {}
        service_id = labels.get(SERVICE_DATA_LABEL_SERVICE_ID)
        if (
            labels.get(ENVIRONMENT_LABEL_MANAGED) != "true"
            or not service_id
            or not runner_owns(labels, runner_id)
        ):
            continue
        size = (volume.get("UsageData") or {}).get("Size")
        if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
            found[service_id] = size
    return found


@dataclass(frozen=True)
class Measurement:
    used_bytes: int
    measured_at: float


class ServiceDataUsage:
    """What the runner last measured of its service-data volumes, in memory (a restart measures
    again on its first sweep), and the limits it last saw for them. Never a decision on its own:
    the sweep and the create read it."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self.measured: dict[str, Measurement] = {}
        self.limits: dict[str, int] = {}
        self._lock = asyncio.Lock()

    async def measure(self, docker: Any, runner_id: str) -> dict[str, int]:
        """Measure now (Docker's `system/df?type=volume`, bounded) and remember it. Returns
        `{service_id: bytes}`. A timeout or a Docker error is logged and keeps the earlier
        numbers; the result is then empty."""
        async with self._lock:
            try:
                async with asyncio.timeout(SERVICE_DATA_MEASURE_TIMEOUT_SECONDS):
                    df = await docker._query_json("system/df", params={"type": "volume"})
            except TimeoutError:
                logger.warning(
                    "measuring the service data volumes took longer than %.0fs; "
                    "keeping the earlier numbers",
                    SERVICE_DATA_MEASURE_TIMEOUT_SECONDS,
                )
                return {}
            except (DockerError, DockerUnavailableError, OSError) as exc:
                logger.warning("could not measure the service data volumes: %r", exc)
                return {}
            usage = parse_volume_usage(df if isinstance(df, Mapping) else {}, runner_id)
            now = self._clock()
            for service_id, used in usage.items():
                self.measured[service_id] = Measurement(used, now)
            return usage

    def fresh(self, service_id: str) -> Measurement | None:
        """The service's measurement when it is recent enough to decide a create on."""
        found = self.measured.get(service_id)
        if found is not None and self._clock() - found.measured_at <= (
            SERVICE_DATA_MEASURE_MAX_AGE_SECONDS
        ):
            return found
        return None

    def forget(self, service_id: str) -> None:
        self.measured.pop(service_id, None)
        self.limits.pop(service_id, None)

    async def locked_at_create(
        self, docker: Any, runner_id: str, service_id: str, limit_mb: int
    ) -> bool:
        """Whether a sandbox created now must mount the folder read-only: the volume is over
        *limit_mb*. The sweep's measurement when it is recent, else one now; unknown (a failed
        measurement) mounts read-write, since a service must not lose its data folder to a
        measurement problem. Remembers the limit."""
        self.limits[service_id] = limit_mb
        found = self.fresh(service_id)
        if found is None:
            await self.measure(docker, runner_id)
            found = self.measured.get(service_id)
        return found is not None and over_limit(found.used_bytes, limit_mb)


async def list_service_data(
    docker: Any, runner_id: str, usage: ServiceDataUsage, sandboxes: list[Mapping[str, Any]]
) -> ServiceDataList:
    """`GET /service-data`: this runner's volumes (label-filtered; another runner's never
    listed) with the last measurement, the limit and the lock state. *sandboxes* are this runner's
    sandbox summaries: a running one with a data folder states the limit it runs under and
    whether its mount is read-only; with none, the last remembered limit decides."""
    wanted = json.dumps(
        {"label": [f"{ENVIRONMENT_LABEL_MANAGED}=true", SERVICE_DATA_LABEL_SERVICE_ID]}
    )
    try:
        listing = await docker.volumes.list(filters=json.loads(wanted))
    except DockerError as exc:
        raise ServiceDataError(503, f"could not list the data volumes: {exc.message}") from exc
    by_sandbox: dict[str, Mapping[str, Any]] = {}
    for summary in sandboxes:
        sid = _labels_of(summary).get(SERVICE_DATA_LABEL_SERVICE_ID)
        if sid:
            by_sandbox[sid] = summary
    volumes: list[ServiceDataVolume] = []
    for volume in (listing or {}).get("Volumes") or []:
        labels = volume.get("Labels") or {}
        service_id = labels.get(SERVICE_DATA_LABEL_SERVICE_ID)
        if not service_id or not runner_owns(labels, runner_id):
            continue
        measured = usage.measured.get(service_id)
        sandbox = by_sandbox.get(service_id)
        limit = data_limit_mb(sandbox) if sandbox is not None else usage.limits.get(service_id)
        if sandbox is not None and not data_unlocked(sandbox):
            locked = data_readonly_mounted(sandbox)
        else:
            locked = (
                measured is not None
                and limit is not None
                and over_limit(measured.used_bytes, limit)
            )
        volumes.append(
            ServiceDataVolume(
                service_id=service_id,
                used_bytes=measured.used_bytes if measured is not None else None,
                limit_mb=limit,
                locked=locked,
                measured_at=measured.measured_at if measured is not None else None,
                mounted=sandbox is not None,
            )
        )
    volumes.sort(key=lambda v: v.service_id)
    return ServiceDataList(volumes=volumes)


#: Docker Engine releases before this lose `HostConfig.GroupAdd` on an exec when the containerd
#: image store is used (moby v24 `getUserFromContainerd`), so the calls would not hold the data
#: folder's group.
DATA_MIN_CONTAINERD_ENGINE_VERSION = (25, 0, 0)


def containerd_image_store(info: Mapping[str, Any]) -> bool:
    """Whether `docker info` says the daemon uses the containerd image store."""
    for entry in info.get("DriverStatus") or []:
        if (
            isinstance(entry, (list, tuple))
            and len(entry) == 2
            and entry[0] == "driver-type"
            and entry[1] == "io.containerd.snapshotter.v1"
        ):
            return True
    return str(info.get("Driver") or "") == "overlayfs"


async def check_data_folder_engine(docker: Any) -> None:
    """Refuse a data folder on a Docker Engine older than 25 that uses the containerd image
    store: its exec drops `GroupAdd`, so the calls would not share the folder (raises
    `ServiceDataError` 409 saying so). Read on every create of a sandbox with a folder; a daemon
    that does not say is trusted."""
    from backend.sandbox_runner.egress import engine_version

    try:
        info = await docker.system.info()
        engine = str((await docker.version()).get("Version") or "")
    except DockerError:
        return
    version = engine_version(engine)
    if (
        isinstance(info, Mapping)
        and version is not None
        and version < DATA_MIN_CONTAINERD_ENGINE_VERSION
        and containerd_image_store(info)
    ):
        raise ServiceDataError(
            409,
            f"A persistent data folder needs Docker Engine 25 or newer when the daemon uses the "
            f"containerd image store (older engines drop the folder's group on every call); "
            f"this daemon reports {engine!r}. Upgrade Docker or switch the image store off.",
        )


def build_init_body(*, image: str, service_id: str, runner_id: str, runtime: str) -> dict[str, Any]:
    """The create body of the init container (see the module docstring)."""
    return {
        "Image": image,
        "Entrypoint": ["/bin/sh", "-c", INIT_SCRIPT],
        "Cmd": [],
        "User": f"0:{SERVICE_DATA_GID}",
        "WorkingDir": "/",
        "Env": [],
        "AttachStdin": False,
        "AttachStdout": False,
        "AttachStderr": False,
        "OpenStdin": False,
        "Tty": False,
        # Managed and this runner's: a leftover (this runner crashed before removing it) is a
        # stopped sandbox-less container the sweep removes.
        "Labels": service_data_labels(service_id, runner_id),
        "HostConfig": {
            "NetworkMode": "none",
            "CapDrop": ["ALL"],
            "CapAdd": ["CHOWN"],
            "SecurityOpt": ["no-new-privileges"],
            "ReadonlyRootfs": True,
            "Mounts": [service_data_mount(service_id, runner_id)],
            "Memory": _INIT_MEMORY_BYTES,
            "MemorySwap": _INIT_MEMORY_BYTES,
            "PidsLimit": _INIT_PIDS,
            "Runtime": runtime,
            "RestartPolicy": {"Name": "no"},
            "CgroupnsMode": "private",
            "LogConfig": {"Type": "none", "Config": {}},
        },
    }


async def ensure_service_data_volume(
    docker: Any, *, image: str, service_id: str, runner_id: str, runtime: str
) -> None:
    """Create *service_id*'s volume if it is missing and set its root's owner and mode.
    Raises `ServiceDataError` (the caller maps its status); a missing image is a 404, so the
    caller's rebuild-and-retry applies."""
    name = service_data_volume_name(service_id)
    try:
        volume = await docker.volumes.create(
            {"Name": name, "Labels": service_data_labels(service_id, runner_id)}
        )
        existing = await volume.show()
    except DockerError as exc:
        raise ServiceDataError(503, f"could not create the data folder: {exc.message}") from exc
    # Docker returns the volume that already has the name, whatever labels were asked for:
    # one of another runner (two runners on one Docker host) is never taken over.
    if not runner_owns(existing.get("Labels"), runner_id):
        raise ServiceDataError(409, "the service's data volume belongs to another runner")
    body = build_init_body(image=image, service_id=service_id, runner_id=runner_id, runtime=runtime)
    container = None
    try:
        container = await docker.containers.create(config=body)
        await container.start()
        async with asyncio.timeout(_INIT_SECONDS):
            result = await container.wait()
        code = result.get("StatusCode")
        if code != 0:
            raise ServiceDataError(
                503,
                f"setting up the data folder failed (exit code {code}); is /bin/sh in the image?",
            )
    except DockerError as exc:
        if exc.status == 404:
            raise ServiceDataError(404, f"image {image!r} is not on the Docker host") from exc
        raise ServiceDataError(503, f"could not set up the data folder: {exc.message}") from exc
    except TimeoutError as exc:
        raise ServiceDataError(503, "setting up the data folder timed out") from exc
    finally:
        if container is not None:
            try:
                await container.delete(force=True)
            except DockerError as exc:
                if exc.status != 404:
                    logger.warning("could not remove a data-folder init container: %r", exc)


async def remove_service_data(docker: Any, *, service_id: str, runner_id: str) -> bool:
    """Remove *service_id*'s volume. True when one existed and is gone, False when this runner
    has none (nothing to do, never an error, also for another runner's volume of that name).
    Docker refuses a volume a container still has mounted: that is a 409 (the caller removes the
    service's sandboxes first)."""
    name = service_data_volume_name(service_id)
    try:
        volume = await docker.volumes.get(name)
        existing = await volume.show()
    except DockerError as exc:
        if exc.status == 404:
            return False
        raise ServiceDataError(503, f"could not look for the data volume: {exc.message}") from exc
    labels: Mapping[str, str] = existing.get("Labels") or {}
    if (
        labels.get(ENVIRONMENT_LABEL_MANAGED) != "true"
        or labels.get(SERVICE_DATA_LABEL_SERVICE_ID) != service_id
        or not runner_owns(labels, runner_id)
    ):
        return False
    try:
        await volume.delete()
    except DockerError as exc:
        if exc.status == 404:
            return False
        if exc.status == 409:
            raise ServiceDataError(
                409, "the service's data volume is still in use by a running sandbox"
            ) from exc
        raise ServiceDataError(503, f"could not remove the data volume: {exc.message}") from exc
    logger.info("removed the data volume of deleted service %s", service_id)
    return True
