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
capabilities that command needs (`CHOWN`, `FOWNER`), no network, a read-only root filesystem, a
tiny memory and pids limit, and the volume as the only mount; it changes the ROOT of the volume
only (never recursive) and is removed when it ends. It runs each time a service sandbox is
created, so a volume left half set up by a crash heals itself.

**What Docker cannot give a named volume**: `nosuid`, `nodev` and `noexec` mount flags. A
`Type: volume` mount takes none (they exist for tmpfs and, through the local driver's `o=bind`,
only for a host path CollHive must not name). The container's own hardening makes the first two
moot (`no-new-privileges`, every capability dropped, Docker's device cgroup); `noexec` is not
available, and the service's own code is run from `/work` and `/tmp` (both exec) anyway.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

from backend.constants import (
    ENVIRONMENT_CONTAINER_UID,
    ENVIRONMENT_LABEL_MANAGED,
    SERVICE_DATA_DIR,
    SERVICE_DATA_GID,
    SERVICE_DATA_LABEL_SERVICE_ID,
)
from backend.sandbox_runner.config import runner_owns
from backend.sandbox_runner.docker_backend import (
    DockerError,
    service_data_labels,
    service_data_mount,
    service_data_volume_name,
)

logger = logging.getLogger(__name__)

# The init container: what it runs, and how long it may take.
_INIT_SECONDS = 60.0
_INIT_MEMORY_BYTES = 64 * 1024 * 1024
_INIT_PIDS = 32
# `chown` sets the owner and group of the volume's root, `chmod` the setgid + group mode. The
# group is the exec's own gid (`User: 0:<gid>`), so the setgid bit survives without CAP_FSETID.
INIT_SCRIPT = (
    f"chown {ENVIRONMENT_CONTAINER_UID}:{SERVICE_DATA_GID} {SERVICE_DATA_DIR} "
    f"&& chmod 2770 {SERVICE_DATA_DIR}"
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
            "CapAdd": ["CHOWN", "FOWNER"],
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
