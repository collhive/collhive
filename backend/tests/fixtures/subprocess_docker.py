"""A Docker stand-in that runs execs as real local subprocesses.

Lets pydantic-ai's workspace conformance kit drive `DockerWorkspaceBackend`'s
real exec machinery — the argv wrapper, streamed and capped output, exit
detection with a background child holding the pipe, the timeout and
cancellation kills by `COLLHIVE_EXEC_ID` marker (the kill script really scans
`/proc/*/environ` and signals real processes) and the shell-derived
filesystem — on a host with no Docker daemon.

It emulates only the aiodocker surface the runner uses (containers
create/get/container/list, start/show/delete, exec, exec start/inspect, the
multiplexed stream, images list/inspect/delete, and — egress —
networks create/list/get, show/connect/disconnect/delete, with Docker's own
refusals: a duplicate name, an overlapping subnet, removing a network with
endpoints, creating a container on a missing network). A container is a directory
standing in for `/work`; deleting it SIGKILLs its processes and removes the
directory, as `docker rm -f` does. `EmulatedHandle` stands in for the
runner's `DockerHandle`, so the whole `SandboxService` and its HTTP API run
against it. It isolates nothing: hardening is the create body's
job, asserted separately, and the real-daemon kit run is
`backend/tests/integration/test_docker_workspace_conformance.py`.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import shutil
import signal
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import Any

from aiodocker.exceptions import DockerError

import backend.sandbox_runner.docker_backend as docker_backend

_CHUNK = 64 * 1024


class _Message:
    def __init__(self, stream: int, data: bytes) -> None:
        self.stream = stream
        self.data = data


class _Transport:
    """What aiodocker's attach connection gives: a socket that can half-close (EOF on stdin while
    the output stays readable)."""

    def __init__(self, execution: _Exec) -> None:
        self._execution = execution

    def can_write_eof(self) -> bool:
        return True

    def write_eof(self) -> None:
        process = self._execution.process
        if process is not None and process.stdin is not None and not process.stdin.is_closing():
            process.stdin.close()


class _Connection:
    def __init__(self, execution: _Exec) -> None:
        self.transport = _Transport(execution)


class _Response:
    def __init__(self, execution: _Exec) -> None:
        self.connection = _Connection(execution)


class _Stream:
    def __init__(self, execution: _Exec) -> None:
        self._execution = execution
        self._resp = _Response(execution)
        self._queue: asyncio.Queue[_Message | None] = asyncio.Queue()
        self._pumps: list[asyncio.Task] = []
        self._open = 0

    async def __aenter__(self) -> _Stream:
        process = await self._execution.spawn()
        for number, pipe in ((1, process.stdout), (2, process.stderr)):
            self._open += 1
            self._pumps.append(asyncio.ensure_future(self._pump(number, pipe)))
        return self

    async def _pump(self, number: int, pipe: asyncio.StreamReader) -> None:
        try:
            while data := await pipe.read(_CHUNK):
                await self._queue.put(_Message(number, data))
        finally:
            self._open -= 1
            if self._open == 0:
                await self._queue.put(None)

    async def read_out(self) -> _Message | None:
        return await self._queue.get()

    async def write_in(self, data: bytes) -> None:
        stdin = self._execution.process.stdin
        stdin.write(data)
        await stdin.drain()

    async def __aexit__(self, *exc: object) -> None:
        # aiodocker's close(): EOF on stdin, then the attach connection goes.
        stdin = self._execution.process.stdin if self._execution.process else None
        if stdin is not None and not stdin.is_closing():
            stdin.close()
            with suppress(ConnectionError):
                await stdin.wait_closed()
        for pump in self._pumps:
            pump.cancel()
        await asyncio.gather(*self._pumps, return_exceptions=True)


class _Exec:
    def __init__(
        self, container: EmulatedContainer, cmd: list[str], env: dict[str, str], stdin: bool
    ) -> None:
        self._container = container
        self._cmd = cmd
        self._env = env
        self._stdin = stdin
        self.process: asyncio.subprocess.Process | None = None

    def start(self, *, detach: bool = False) -> _Stream:
        assert detach is False
        return _Stream(self)

    async def spawn(self) -> asyncio.subprocess.Process:
        self.process = await asyncio.create_subprocess_exec(
            *self._cmd,
            stdin=subprocess.PIPE if self._stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self._container.root,
            env=self._env,
            start_new_session=True,
        )
        self._container.processes.append(self.process)
        self._container.markers[self.process.pid] = self._env.get("COLLHIVE_EXEC_ID", "")
        return self.process

    async def inspect(self) -> dict[str, Any]:
        if self._container.removed:
            raise DockerError(404, "No such exec instance")
        process = self.process
        if process is None or process.returncode is None:
            return {"Running": process is not None, "ExitCode": None}
        code = process.returncode
        return {"Running": False, "ExitCode": code if code >= 0 else 128 - code}


class _FixedExec:
    """An exec that has already finished with *exit_code* and no output."""

    def __init__(self, exit_code: int) -> None:
        self._exit_code = exit_code

    def start(self, *, detach: bool = False) -> _FixedStream:
        return _FixedStream()

    async def inspect(self) -> dict[str, Any]:
        return {"Running": False, "ExitCode": self._exit_code}


class _FixedStream:
    async def __aenter__(self) -> _FixedStream:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def read_out(self) -> None:
        return None


class EmulatedContainer:
    def __init__(
        self,
        container_id: str,
        root: Path,
        config: dict[str, Any],
        image_id: str = "",
        name: str = "",
    ) -> None:
        self.id = container_id
        self.name = name
        self.root = root
        self.config = config
        self.image_id = image_id
        self.started = False
        self.stopped = False
        self.removed = False
        self.processes: list[asyncio.subprocess.Process] = []
        self.markers: dict[int, str] = {}
        # The reaper is emulated, never run (it would sweep this host's own
        # processes). Knobs: make it fail to start, or report survivors.
        self.reaper_fails = False
        self.reaper_survivors = False
        self.reaps: list[list[str]] = []
        # What `stats(stream=False)` answers (a Docker stats sample, two
        # readings in one), and a knob to make it hang.
        self.stats_sample: dict[str, Any] = {}
        self.stats_hangs = False
        # The emulated networks this container is attached to.
        self.docker_networks: list[EmulatedNetwork] = []

    @property
    def running(self) -> bool:
        return self.started and not self.stopped

    @property
    def _container(self) -> dict[str, Any]:
        """The inspect shape (what `containers.get` returns)."""
        return {
            "Id": self.id,
            "Config": {"Labels": self.config.get("Labels"), "Image": self.config.get("Image")},
            "State": {
                "Running": self.running,
                "Status": "running" if self.running else ("exited" if self.stopped else "created"),
            },
            "Image": self.image_id,
        }

    def summary(self) -> EmulatedSummary:
        """The list shape (what `containers.list` returns)."""
        return EmulatedSummary(
            self.id,
            {
                "Id": self.id,
                "Labels": self.config.get("Labels") or {},
                "State": "running" if self.running else ("exited" if self.stopped else "created"),
                "Image": self.config.get("Image"),
                "ImageID": self.image_id,
            },
        )

    def __getitem__(self, key: str) -> Any:
        return self._container[key]

    async def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.started = True

    async def show(self) -> dict[str, Any]:
        if self.removed:
            raise DockerError(404, "No such container")
        return self._container

    async def stats(self, *, stream: bool = True, **_kwargs: Any) -> list[dict[str, Any]]:
        if self.removed:
            raise DockerError(404, "No such container")
        if self.stats_hangs:
            await asyncio.sleep(3600)
        return [self.stats_sample]

    async def delete(self, **_kwargs: Any) -> None:
        if self.removed:
            raise DockerError(404, "No such container")
        self.removed = True
        for network in self.docker_networks:
            network.endpoints.pop(self.id, None)
        for process in self.processes:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
        shutil.rmtree(self.root, ignore_errors=True)

    async def exec(self, cmd: list[str], **kwargs: Any) -> _Exec:
        if self.removed:
            raise DockerError(404, "No such container")
        if not self.running:
            raise DockerError(409, "container is not running")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.root),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            **(kwargs.get("environment") or {}),
        }
        if len(cmd) > 2 and cmd[2] == docker_backend._REAP_SCRIPT:
            return await self._reap(list(cmd[4:]))
        return _Exec(self, list(cmd), env, bool(kwargs.get("stdin")))

    async def _reap(self, spared: list[str]) -> _FixedExec:
        """What `_REAP_SCRIPT` does, on this container's own processes only:
        kill every process group whose command is not spared, then check."""
        self.reaps.append(spared)
        if self.reaper_fails:
            raise DockerError(
                500, "OCI runtime exec failed: fork: resource temporarily unavailable"
            )
        for process in self.processes:
            # Only groups whose leader we still hold: a finished leader's pid
            # (and so its group id) may already belong to another process on
            # this shared host, which an emulator must never signal.
            if process.returncode is None and self.markers.get(process.pid) not in spared:
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
        return _FixedExec(3 if self.reaper_survivors else 0)


class EmulatedSummary:
    def __init__(self, container_id: str, data: dict[str, Any]) -> None:
        self.id = container_id
        self._container = data


def _label_filter(filters: str | None) -> list[str]:
    return json.loads(filters).get("label", []) if filters else []


class _Containers:
    def __init__(self, docker: EmulatedDocker) -> None:
        self._docker = docker

    async def create(self, *, config: dict[str, Any]) -> EmulatedContainer:
        image = self._docker.images.by_tag(config.get("Image", ""))
        if image is None and self._docker.require_images:
            raise DockerError(404, f"No such image: {config.get('Image')}")
        mode = (config.get("HostConfig") or {}).get("NetworkMode", "default")
        network = None
        if mode not in ("none", "default", "bridge", "host"):
            network = self._docker.networks.find(mode)
            if network is None:
                raise DockerError(404, f"network {mode} not found")
        self._docker.count += 1
        container_id = f"{self._docker.count:064x}"
        container = EmulatedContainer(
            container_id, self._docker.root, config, image["Id"] if image else ""
        )
        self._docker.by_id[container.id] = container
        if network is not None:
            network.attach(container, aliases=[])
        return container

    async def get(self, container_id: str) -> EmulatedContainer:
        container = self._docker.by_id.get(container_id) or self._docker.by_name.get(container_id)
        if container is None or container.removed:
            raise DockerError(404, "No such container")
        return container

    def container(self, container_id: str) -> EmulatedContainer:
        container = self._docker.by_id.get(container_id)
        if container is None:
            container = EmulatedContainer(container_id, self._docker.root, {})
            container.removed = True
        return container

    async def list(self, **params: Any) -> list[EmulatedSummary]:
        include_stopped = bool(params.get("all"))
        wanted = _label_filter(params.get("filters"))
        found = []
        for container in self._docker.by_id.values():
            if container.removed or (not include_stopped and not container.running):
                continue
            labels = container.config.get("Labels") or {}
            pairs = {f"{key}={value}" for key, value in labels.items()}
            if all(want in pairs for want in wanted):
                found.append(container.summary())
        return found


class _Images:
    def __init__(self) -> None:
        self.images: dict[str, dict[str, Any]] = {}

    def add(self, tag: str | None, *, created: float, labels: dict[str, str] | None = None) -> str:
        """*tag* None: a dangling (untagged) image, as Docker lists it."""
        image_id = f"sha256:{len(self.images) + 1:064x}"
        self.images[image_id] = {
            "Id": image_id,
            "RepoTags": [tag] if tag else [],
            "Created": int(created),
            "Labels": labels or {},
        }
        return image_id

    def by_tag(self, ref: str) -> dict[str, Any] | None:
        for image in self.images.values():
            if ref in image["RepoTags"] or ref == image["Id"]:
                return image
        return None

    async def list(self, *, filters: dict[str, list[str]] | None = None) -> list[dict[str, Any]]:
        filters = filters or {}
        patterns = filters.get("reference", [])
        dangling = filters.get("dangling") == ["true"]
        # `key=value`, or a bare `key` (any value), as Docker's label filter reads them
        labels = [label.partition("=") for label in filters.get("label", [])]
        return [
            dict(image)
            for image in self.images.values()
            if (
                not patterns
                or any(fnmatch.fnmatch(t, p) for t in image["RepoTags"] for p in patterns)
            )
            and (not dangling or not image["RepoTags"])
            and all(
                k in image.get("Labels", {}) and (not sep or image["Labels"][k] == v)
                for k, sep, v in labels
            )
        ]

    async def inspect(self, ref: str) -> dict[str, Any]:
        image = self.by_tag(ref)
        if image is None:
            raise DockerError(404, f"No such image: {ref}")
        return dict(image)

    async def delete(self, ref: str, **_kwargs: Any) -> list[Any]:
        image = self.by_tag(ref)
        if image is None:
            raise DockerError(404, f"No such image: {ref}")
        del self.images[image["Id"]]
        return []


class EmulatedNetwork:
    def __init__(self, docker: EmulatedDocker, network_id: str, config: dict[str, Any]) -> None:
        self.docker = docker
        self.id = network_id
        self.config = config
        self.removed = False
        # container id -> aliases
        self.endpoints: dict[str, list[str]] = {}
        self.connects: list[dict[str, Any]] = []
        self.disconnects: list[dict[str, Any]] = []

    @property
    def name(self) -> str:
        return self.config["Name"]

    def info(self) -> dict[str, Any]:
        return {
            "Id": self.id,
            "Name": self.name,
            "Driver": self.config.get("Driver", "bridge"),
            "Internal": bool(self.config.get("Internal")),
            "IPAM": self.config.get("IPAM") or {},
            "Options": self.config.get("Options") or {},
            "Labels": self.config.get("Labels") or {},
            "Containers": {cid: {"Aliases": aliases} for cid, aliases in self.endpoints.items()},
        }

    def attach(self, container: EmulatedContainer, aliases: list[str]) -> None:
        self.endpoints[container.id] = aliases
        container.docker_networks.append(self)

    async def show(self) -> dict[str, Any]:
        if self.removed:
            raise DockerError(404, f"network {self.name} not found")
        return self.info()

    async def connect(self, config: dict[str, Any]) -> None:
        self.connects.append(config)
        if self.removed:
            raise DockerError(404, f"network {self.name} not found")
        if self.docker.fail_connect:
            raise DockerError(500, "emulated connect failure")
        container = await self.docker.containers.get(config["Container"])
        if container.id in self.endpoints:
            raise DockerError(403, "endpoint already exists in network")
        self.attach(container, list((config.get("EndpointConfig") or {}).get("Aliases") or []))

    async def disconnect(self, config: dict[str, Any]) -> None:
        self.disconnects.append(config)
        container = self.docker.by_id.get(config["Container"]) or self.docker.by_name.get(
            config["Container"]
        )
        if self.removed or container is None or container.id not in self.endpoints:
            raise DockerError(404, "not connected")
        del self.endpoints[container.id]
        container.docker_networks.remove(self)

    async def delete(self) -> bool:
        if self.removed:
            raise DockerError(404, f"network {self.name} not found")
        if self.endpoints:
            raise DockerError(
                403, f"error while removing network: {self.name} has active endpoints"
            )
        self.removed = True
        return True


class _Networks:
    def __init__(self, docker: EmulatedDocker) -> None:
        self._docker = docker
        self.by_id: dict[str, EmulatedNetwork] = {}

    def live(self) -> list[EmulatedNetwork]:
        return [n for n in self.by_id.values() if not n.removed]

    def find(self, ref: str) -> EmulatedNetwork | None:
        for network in self.live():
            if ref in (network.id, network.name):
                return network
        return None

    async def create(self, config: dict[str, Any]) -> EmulatedNetwork:
        import ipaddress

        if self.find(config["Name"]) is not None:
            raise DockerError(409, f"network with name {config['Name']} already exists")
        wanted = [
            ipaddress.ip_network(c["Subnet"])
            for c in (config.get("IPAM") or {}).get("Config") or []
        ]
        for network in self.live():
            for c in (network.config.get("IPAM") or {}).get("Config") or []:
                if any(ipaddress.ip_network(c["Subnet"]).overlaps(w) for w in wanted):
                    raise DockerError(403, "Pool overlaps with other one on this address space")
        self._docker.network_count += 1
        network = EmulatedNetwork(self._docker, f"{self._docker.network_count:064x}", config)
        self.by_id[network.id] = network
        self._docker.network_creates.append(config)
        return network

    async def list(self, *, filters: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        wanted = (filters or {}).get("label", [])
        if isinstance(wanted, str):
            wanted = [wanted]
        found = []
        for network in self.live():
            labels = network.config.get("Labels") or {}
            pairs = {f"{k}={v}" for k, v in labels.items()} | set(labels)
            if all(w in pairs for w in wanted):
                found.append(network.info())
        return found

    async def get(self, ref: str) -> EmulatedNetwork:
        network = self.find(ref)
        if network is None:
            raise DockerError(404, f"network {ref} not found")
        return network


class EmulatedDocker:
    """Every container of one emulated daemon shares *root* as its `/work`
    (the backend's working directory is patched to it by the test). With
    *require_images*, a create needs its image added first (`images.add`)."""

    def __init__(self, root: Path, *, require_images: bool = False) -> None:
        self.root = root
        self.require_images = require_images
        self.count = 0
        self.by_id: dict[str, EmulatedContainer] = {}
        self.by_name: dict[str, EmulatedContainer] = {}
        self.containers = _Containers(self)
        self.images = _Images()
        self.network_count = 0
        self.network_creates: list[dict[str, Any]] = []
        self.networks = _Networks(self)
        self.fail_connect = False
        # What `version()` reports (the runner refuses internet access below
        # 26.0.0 — CVE-2024-29018), and how often it was asked.
        self.engine_version = "26.1.5"
        self.version_reads = 0

    def add_named(
        self, name: str, *, labels: dict[str, str] | None = None, running: bool = True
    ) -> EmulatedContainer:
        """A container the runner did not create (the egress proxy), by name."""
        self.count += 1
        container = EmulatedContainer(
            f"{self.count:064x}", self.root, {"Labels": labels or {}}, name=name
        )
        container.started = running
        self.by_id[container.id] = container
        self.by_name[name] = container
        return container

    async def version(self) -> dict[str, Any]:
        self.version_reads += 1
        return {"Version": self.engine_version}

    async def close(self) -> None:
        for container in self.by_id.values():
            if not container.removed and not container.name:
                await container.delete()


class EmulatedHandle:
    """Stands in for `docker_backend.DockerHandle` over an `EmulatedDocker`."""

    def __init__(
        self,
        docker: EmulatedDocker,
        *,
        reachable: bool = True,
        swap_limit: bool | None = True,
    ) -> None:
        self.docker = docker
        self._reachable = reachable
        self._swap_limit = swap_limit
        self.closed = False

    async def swap_limit_supported(self) -> bool | None:
        return self._swap_limit

    def client(self) -> EmulatedDocker:
        return self.docker

    async def reachable(self) -> bool:
        return self._reachable

    async def host_capacity(self) -> tuple[int | None, int | None]:
        """The emulated daemon says nothing about its host."""
        return None, None

    async def aclose(self) -> None:
        self.closed = True
        await self.docker.close()
