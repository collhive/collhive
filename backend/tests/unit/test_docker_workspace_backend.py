"""`DockerWorkspaceBackend` without a Docker daemon.

Two parts:

- the hardened container-create body, asserted field by field, plus the
  keys that must NEVER appear (privileged, binds, devices, host
  namespaces...);
- the exec path against a fake aiodocker at the client seam (containers,
  execs and their multiplexed output stream): output is capped WHILE it is
  read and the command is killed at the cap, a timeout kills it, a
  background child holding the pipe does not hang a finished command, and
  a gone container is `WorkspaceUnavailableError`.

The real-daemon behaviour is the conformance kit's job
(`backend/tests/integration/test_docker_workspace_conformance.py`).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from aiodocker.exceptions import DockerError
from pydantic_ai.workspaces import (
    SupportsCommands,
    SupportsFilesystem,
    WorkspaceBackend,
    WorkspaceError,
    WorkspaceOutputLimitError,
    WorkspaceRef,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)

import backend.sandbox_runner.docker_backend as docker_backend
from backend.constants import (
    ENVIRONMENT_CONTAINER_GID,
    ENVIRONMENT_CONTAINER_MEMORY_BYTES,
    ENVIRONMENT_CONTAINER_NANO_CPUS,
    ENVIRONMENT_CONTAINER_PIDS_LIMIT,
    ENVIRONMENT_CONTAINER_SHM_BYTES,
    ENVIRONMENT_CONTAINER_UID,
    ENVIRONMENT_TMP_TMPFS_BYTES,
    ENVIRONMENT_WORK_TMPFS_BYTES,
)
from backend.sandbox_runner.docker_backend import (
    PROVIDER,
    ContainerSpec,
    DockerWorkspaceBackend,
    SandboxDestroyedError,
    SandboxEgress,
    build_container_create_body,
)

SPEC = ContainerSpec(
    image="collhive-env/env-1:abc123",
    environment_id="env-1",
    session_id="sess-1",
    definition_hash="abc123",
    runtime="runc",
    idle_ttl=900,
    max_lifetime=7200,
    created_at=1_760_000_000,
)
USER = f"{ENVIRONMENT_CONTAINER_UID}:{ENVIRONMENT_CONTAINER_GID}"

# ---------------------------------------------------------------------------
# The create body
# ---------------------------------------------------------------------------

_FORBIDDEN_TOP_LEVEL = {"Volumes", "ExposedPorts", "NetworkingConfig", "Healthcheck"}
_FORBIDDEN_HOST_CONFIG = {
    "Privileged",
    "Binds",
    "VolumesFrom",
    "VolumeDriver",
    "Devices",
    "DeviceRequests",
    "DeviceCgroupRules",
    "CapAdd",
    "PidMode",
    "IpcMode",
    "UTSMode",
    "UsernsMode",
    "Cgroup",
    "CgroupParent",
    "PortBindings",
    "PublishAllPorts",
    "Links",
    "ExtraHosts",
    "Sysctls",
    "OomKillDisable",
    "MaskedPaths",
    "ReadonlyPaths",
}
# `Mounts` and `GroupAdd` are forbidden too, except on a service sandbox with a persistent data
# folder (test_service_storage_*): `assert_no_mounts` is how every other case is held to it.


def assert_no_mounts(body):
    host = body["HostConfig"]
    assert "Binds" not in host
    assert "Mounts" not in host
    assert "GroupAdd" not in host
    assert "Volumes" not in body
    assert "VolumesFrom" not in host


def test_create_body_is_exactly_the_hardened_shape():
    body = build_container_create_body(SPEC)
    assert body == {
        "Image": "collhive-env/env-1:abc123",
        "Entrypoint": ["sleep"],
        "Cmd": ["infinity"],
        "User": USER,
        "WorkingDir": "/work",
        "Env": ["HOME=/work", "TMPDIR=/tmp"],
        "AttachStdin": False,
        "AttachStdout": False,
        "AttachStderr": False,
        "OpenStdin": False,
        "Tty": False,
        "Labels": {
            "collhive.managed": "true",
            "collhive.runner_id": "default",
            "collhive.environment_id": "env-1",
            "collhive.session_id": "sess-1",
            "collhive.definition_hash": "abc123",
            "collhive.idle_ttl": "900",
            "collhive.max_lifetime": "7200",
            "collhive.created_at": "1760000000",
        },
        "HostConfig": {
            "NetworkMode": "none",
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "ReadonlyRootfs": True,
            "Tmpfs": {
                "/work": (
                    f"rw,exec,nosuid,nodev,size={ENVIRONMENT_WORK_TMPFS_BYTES},"
                    f"uid={ENVIRONMENT_CONTAINER_UID},gid={ENVIRONMENT_CONTAINER_GID},mode=0700"
                ),
                "/tmp": f"rw,exec,nosuid,nodev,size={ENVIRONMENT_TMP_TMPFS_BYTES},mode=1777",
            },
            "ShmSize": ENVIRONMENT_CONTAINER_SHM_BYTES,
            "NanoCpus": ENVIRONMENT_CONTAINER_NANO_CPUS,
            "Memory": ENVIRONMENT_CONTAINER_MEMORY_BYTES,
            "MemorySwap": ENVIRONMENT_CONTAINER_MEMORY_BYTES,
            "PidsLimit": ENVIRONMENT_CONTAINER_PIDS_LIMIT,
            "Runtime": "runc",
            "Init": True,
            "RestartPolicy": {"Name": "no"},
            "CgroupnsMode": "private",
            "LogConfig": {"Type": "none", "Config": {}},
        },
    }


@pytest.mark.parametrize("runtime", ["runc", "runsc"])
def test_create_body_never_carries_a_forbidden_key(runtime):
    spec = ContainerSpec(**{**SPEC.__dict__, "runtime": runtime})
    body = build_container_create_body(spec)
    host = body["HostConfig"]
    assert not _FORBIDDEN_TOP_LEVEL & body.keys()
    assert not _FORBIDDEN_HOST_CONFIG & host.keys()
    assert_no_mounts(body)
    assert host["Runtime"] == runtime
    # Non-root, always: never root by name or uid, never an empty user.
    assert body["User"] == USER and not body["User"].startswith("0")
    assert ENVIRONMENT_CONTAINER_UID != 0 and ENVIRONMENT_CONTAINER_GID != 0
    # The default seccomp/AppArmor profiles stay: no override of either.
    assert host["SecurityOpt"] == ["no-new-privileges"]
    assert not any("seccomp" in opt or "apparmor" in opt for opt in host["SecurityOpt"])
    # No host path reaches the container, under any key.
    assert "/var/run/docker.sock" not in repr(body)
    assert set(host["Tmpfs"]) == {"/work", "/tmp"}
    # Never the host's cgroup namespace; never a container log on the host.
    assert host["CgroupnsMode"] == "private"
    assert host["LogConfig"]["Type"] == "none"


def test_create_body_limits_are_positive():
    host = build_container_create_body(SPEC)["HostConfig"]
    assert host["NanoCpus"] > 0
    assert host["Memory"] > 0
    assert host["MemorySwap"] == host["Memory"], "no swap on top of the memory limit"
    assert 0 < host["PidsLimit"] < 10_000


@pytest.mark.parametrize("runtime", ["", "kata", "runc ", "io.containerd.runc.v2"])
def test_create_body_refuses_an_unknown_runtime(runtime):
    with pytest.raises(ValueError, match="runtime"):
        build_container_create_body(ContainerSpec(**{**SPEC.__dict__, "runtime": runtime}))


@pytest.mark.parametrize(("idle_ttl", "max_lifetime"), [(0, 100), (-1, 100), (200, 100), (100, 0)])
def test_create_body_refuses_an_impossible_lease(idle_ttl, max_lifetime):
    spec = ContainerSpec(**{**SPEC.__dict__, "idle_ttl": idle_ttl, "max_lifetime": max_lifetime})
    with pytest.raises(ValueError, match="idle_ttl"):
        build_container_create_body(spec)


def test_the_spec_cannot_express_a_container_setting():
    """The API's only way in is a ContainerSpec: identity, runtime, lease and the size (CPUs,
    memory, /work space - checked against the absolute ranges, nothing else)."""
    assert set(ContainerSpec.__dataclass_fields__) == {
        "image",
        "environment_id",
        "session_id",
        "definition_hash",
        "runtime",
        "idle_ttl",
        "max_lifetime",
        "created_at",
        "egress",
        "service_max_concurrent_calls",
        "service_memory_mib",
        "service_call_nproc",
        "runner_id",
        # The size, bounded by the absolute ranges in the body builder.
        "cpus",
        "memory_mib",
        "work_mib",
        # One verified GPU the runner picked, never a request field.
        "gpu",
        # A service's id, whose named volume is the one mount a sandbox may have.
        "service_data_id",
        # Its limit (a label) and whether the mount is read-only because the folder is full.
        "service_data_size_mb",
        "service_data_readonly",
        # A hook call's writable folder: decides the read-only flag at create, never read after.
        "service_data_unlock",
        # A service's daemons: how many, and the memory and processes they add on top.
        "service_daemon_count",
        "service_daemon_memory_mib",
        "service_daemon_processes",
        # Whether its calls and daemons get the egress proxy's HTTPS_PROXY (a label).
        "service_proxy_env",
        # A workspace's daemons: each one's definition and uid, for the labels (the sandbox's
        # own limits do not change).
        "daemon_defs",
        "daemon_uids",
        # Whether the create carried daemon stdin: a marker label only, never the value.
        "daemon_stdin",
    }
    # Egress names only a per-sandbox network key and the proxy URL
    # (egress); the builder checks both.
    assert set(SandboxEgress.__dataclass_fields__) == {"key", "proxy_url"}


# --- egress (egress) ---------------------------------------------

EGRESS = SandboxEgress(key="0123456789abcdef0123456789abcdef", proxy_url="http://egress-proxy:3128")


def test_without_egress_the_body_is_byte_identical_to_before():
    """`egress=None` (the default) must not change one byte of the body."""
    assert SPEC.egress is None
    explicit = ContainerSpec(**{**SPEC.__dict__, "egress": None})
    assert build_container_create_body(explicit) == build_container_create_body(SPEC)
    assert build_container_create_body(SPEC)["HostConfig"]["NetworkMode"] == "none"


def test_create_body_with_egress_differs_only_in_network_env_and_label():
    plain = build_container_create_body(SPEC)
    body = build_container_create_body(ContainerSpec(**{**SPEC.__dict__, "egress": EGRESS}))
    proxy = "http://egress-proxy:3128"
    assert body["Env"] == [
        "HOME=/work",
        "TMPDIR=/tmp",
        f"HTTP_PROXY={proxy}",
        f"HTTPS_PROXY={proxy}",
        f"http_proxy={proxy}",
        f"https_proxy={proxy}",
        "NO_PROXY=",
        "no_proxy=",
    ]
    assert body["Labels"] == {
        **plain["Labels"],
        "collhive.sandbox_network": "0123456789abcdef0123456789abcdef",
    }
    assert body["HostConfig"] == {
        **plain["HostConfig"],
        "NetworkMode": "collhive-sandbox-0123456789abcdef0123456789abcdef",
    }
    assert {k: v for k, v in body.items() if k not in ("Env", "Labels", "HostConfig")} == {
        k: v for k, v in plain.items() if k not in ("Env", "Labels", "HostConfig")
    }
    assert not _FORBIDDEN_TOP_LEVEL & body.keys()
    assert not _FORBIDDEN_HOST_CONFIG & body["HostConfig"].keys()
    assert_no_mounts(body)
    # The builder never mutates shared state: the plain body is unchanged.
    assert build_container_create_body(SPEC) == plain


@pytest.mark.parametrize(
    "key",
    [
        "",
        "host",
        "bridge",
        "0123456789ABCDEF0123456789ABCDEF",
        "0123456789abcdef0123456789abcde",
        "0123456789abcdef0123456789abcdef0",
        "../0123456789abcdef0123456789abc",
        "0123456789abcdef0123456789abcde\n",
    ],
)
def test_create_body_refuses_any_other_network(key):
    spec = ContainerSpec(**{**SPEC.__dict__, "egress": SandboxEgress(key, EGRESS.proxy_url)})
    with pytest.raises(ValueError, match="network key"):
        build_container_create_body(spec)


@pytest.mark.parametrize(
    "proxy_url",
    [
        "",
        "http://egress-proxy",
        "http://egress-proxy:0",
        "http://egress-proxy:3128/",
        "https://egress-proxy:3128",
        "http://evil.example:3128",
        "http://10.0.0.1:3128",
        "http://egress-proxy:3128\nX=1",
        "http://user@egress-proxy:3128",
    ],
)
def test_create_body_refuses_any_other_proxy(proxy_url):
    spec = ContainerSpec(**{**SPEC.__dict__, "egress": SandboxEgress(EGRESS.key, proxy_url)})
    with pytest.raises(ValueError, match="egress proxy URL"):
        build_container_create_body(spec)


@pytest.mark.parametrize("field", ["image", "environment_id", "session_id", "definition_hash"])
def test_create_body_refuses_a_blank_identity(field):
    with pytest.raises(ValueError, match=field):
        build_container_create_body(ContainerSpec(**{**SPEC.__dict__, field: " "}))


def test_the_backend_conforms_structurally():
    """Also pins the private pydantic-ai import the filesystem reuses."""
    backend = DockerWorkspaceBackend(FakeDocker(), max_output_bytes=10, spec=SPEC)
    assert isinstance(backend, WorkspaceBackend)
    assert isinstance(backend, SupportsCommands)
    assert isinstance(backend, SupportsFilesystem)
    assert backend.ref is None, "no I/O and no ref before the first operation"


# ---------------------------------------------------------------------------
# A fake aiodocker, at the client seam
# ---------------------------------------------------------------------------


class Message:
    def __init__(self, stream: int, data: bytes) -> None:
        self.stream = stream
        self.data = data


class Command:
    """How one exec behaves. `chunks` are (stream, bytes) read in order; then
    EOF unless `hold_open` (a background child keeps the pipe) or
    `endless` (repeat the chunks until killed). `exits` is when inspect
    stops reporting Running: "after_output", "now", or "on_kill"."""

    def __init__(
        self,
        chunks: list[tuple[int, bytes]] | None = None,
        *,
        exit_code: int = 0,
        exits: str = "after_output",
        hold_open: bool = False,
        endless: bool = False,
    ) -> None:
        self.chunks = chunks or []
        self.exit_code = exit_code
        self.exits = exits
        self.hold_open = hold_open
        self.stdin_bytes = 0
        self.endless = endless
        self.killed = asyncio.Event()
        self.output_done = False
        self.reads = 0


class FakeStream:
    def __init__(self, command: Command) -> None:
        self.command = command
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True

    async def write_in(self, data: bytes) -> None:
        """A command that stopped reading: its pipe fills, the write blocks."""
        self.command.stdin_bytes += len(data)
        if self.command.stdin_bytes > 64 * 1024:
            await asyncio.Event().wait()

    async def read_out(self):
        command = self.command
        await asyncio.sleep(0)
        if command.killed.is_set():
            return None
        if command.endless:
            stream, data = command.chunks[command.reads % len(command.chunks)]
            command.reads += 1
            return Message(stream, data)
        if command.reads < len(command.chunks):
            stream, data = command.chunks[command.reads]
            command.reads += 1
            return Message(stream, data)
        command.output_done = True
        if command.hold_open or command.exits == "on_kill":
            await command.killed.wait()
        return None


class FakeExec:
    def __init__(self, container: FakeContainer, command: Command) -> None:
        self.container = container
        self.command = command

    def start(self, *, detach: bool = False):
        assert detach is False
        return FakeStream(self.command)

    async def inspect(self) -> dict[str, Any]:
        if self.container.removed:
            raise DockerError(404, "No such exec instance")
        command = self.command
        running = {
            "now": False,
            "after_output": not command.output_done,
            "on_kill": not command.killed.is_set(),
        }[command.exits]
        if command.killed.is_set():
            return {"Running": False, "ExitCode": 137}
        return {"Running": running, "ExitCode": None if running else command.exit_code}


class FakeContainer:
    def __init__(self, docker: FakeDocker, container_id: str, config: dict) -> None:
        self.docker = docker
        self.id = container_id
        self.config = config
        self.started = False
        self.removed = False
        self.execs: list[dict[str, Any]] = []
        self.commands: dict[str, Command] = {}
        self.reaped: list[str] = []
        self.reaper_exit = 0
        self.reaper_raises: Exception | None = None
        self.reaper_delay = 0.0
        self.events: list[str] = []

    def __getitem__(self, key: str) -> Any:
        if key == "Config":
            return {"Labels": self.config.get("Labels")}
        if key == "State":
            return {"Running": self.started, "Status": "running" if self.started else "created"}
        raise KeyError(key)

    async def start(self) -> None:
        self.started = True

    async def show(self) -> dict[str, Any]:
        if self.removed:
            raise DockerError(404, "No such container")
        return {"State": {"Running": self.started}}

    async def delete(self, **kwargs) -> None:
        self.removed = True

    async def exec(self, cmd, **kwargs) -> FakeExec:
        if self.removed:
            raise DockerError(404, "No such container")
        self.execs.append({"cmd": list(cmd), **kwargs})
        self.events.append("reap" if cmd[2] == docker_backend._REAP_SCRIPT else "cmd")
        if cmd[2] == docker_backend._REAP_SCRIPT:
            # The reaper kills every command it does not spare (cmd[4:]: its
            # own marker, then the commands still in flight).
            if self.reaper_raises is not None:
                raise self.reaper_raises
            await asyncio.sleep(self.reaper_delay)
            self.events.append("reap-done")
            spared = set(cmd[4:])
            for marker, command in self.commands.items():
                if marker not in spared and not command.killed.is_set():
                    command.killed.set()
                    self.reaped.append(marker)
            return FakeExec(self, Command(exits="now", exit_code=self.reaper_exit))
        command = self.docker.next_command()
        self.commands[kwargs["environment"]["COLLHIVE_EXEC_ID"]] = command
        return FakeExec(self, command)


class FakeContainers:
    def __init__(self, docker: FakeDocker) -> None:
        self.docker = docker

    async def create(self, *, config: dict) -> FakeContainer:
        self.docker.creates += 1
        await asyncio.sleep(self.docker.create_delay)
        container = FakeContainer(self.docker, f"cid-{self.docker.creates}", config)
        self.docker.by_id[container.id] = container
        return container

    async def get(self, container_id: str) -> FakeContainer:
        container = self.docker.by_id.get(container_id)
        if container is None or container.removed:
            raise DockerError(404, "No such container")
        return container

    def container(self, container_id: str) -> FakeContainer:
        return self.docker.by_id[container_id]


class FakeDocker:
    def __init__(self, commands: list[Command] | None = None) -> None:
        self.commands = list(commands or [])
        self.containers = FakeContainers(self)
        self.by_id: dict[str, FakeContainer] = {}
        self.creates = 0
        self.create_delay = 0.0

    def next_command(self) -> Command:
        return self.commands.pop(0) if self.commands else Command(exits="now")


@pytest.fixture(autouse=True)
def _fast_polling(monkeypatch):
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_EXEC_POLL_INTERVAL_SECONDS", 0.005)
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_EXEC_DRAIN_GRACE_SECONDS", 0.05)


def _backend(docker: FakeDocker, cap: int = 1024) -> DockerWorkspaceBackend:
    return DockerWorkspaceBackend(docker, max_output_bytes=cap, spec=SPEC)


def _only_container(docker: FakeDocker) -> FakeContainer:
    assert len(docker.by_id) == 1
    return next(iter(docker.by_id.values()))


def _kills(container: FakeContainer) -> list[str]:
    """The command markers the reaper killed."""
    return container.reaped


def _reaps(container: FakeContainer) -> list[dict[str, Any]]:
    return [e for e in container.execs if e["cmd"][2] == docker_backend._REAP_SCRIPT]


# ---------------------------------------------------------------------------
# Creating and attaching
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_first_operation_creates_starts_and_records_the_ref():
    docker = FakeDocker()
    backend = _backend(docker)
    assert await backend.working_dir() == "/work"
    container = _only_container(docker)
    assert container.started
    assert container.config == build_container_create_body(SPEC)
    assert backend.ref == WorkspaceRef(provider=PROVIDER, id=container.id)


@pytest.mark.asyncio
async def test_concurrent_first_use_creates_one_container():
    docker = FakeDocker()
    docker.create_delay = 0.02
    backend = _backend(docker)
    await asyncio.gather(*(backend.working_dir() for _ in range(5)))
    assert docker.creates == 1


@pytest.mark.asyncio
async def test_a_cancelled_create_still_records_the_ref_and_never_creates_twice():
    docker = FakeDocker()
    docker.create_delay = 0.05
    backend = _backend(docker)
    task = asyncio.ensure_future(backend.working_dir())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.1)  # the shielded create finishes
    container = _only_container(docker)
    assert backend.ref == WorkspaceRef(provider=PROVIDER, id=container.id)
    # The next operation attaches to (and starts) that container.
    assert await backend.working_dir() == "/work"
    assert docker.creates == 1 and container.started


@pytest.mark.asyncio
async def test_attaching_to_a_gone_container_is_unavailable():
    backend = DockerWorkspaceBackend(
        FakeDocker(), max_output_bytes=10, ref=WorkspaceRef(provider=PROVIDER, id="missing")
    )
    with pytest.raises(WorkspaceUnavailableError):
        await backend.working_dir()


@pytest.mark.asyncio
async def test_attaching_to_a_foreign_container_is_unavailable():
    docker = FakeDocker()
    foreign = await docker.containers.create(config={"Labels": {}})
    foreign.started = True
    backend = DockerWorkspaceBackend(
        docker, max_output_bytes=10, ref=WorkspaceRef(provider=PROVIDER, id=foreign.id)
    )
    with pytest.raises(WorkspaceUnavailableError, match="not a CollHive sandbox"):
        await backend.working_dir()


@pytest.mark.asyncio
async def test_attaching_to_a_live_session_container_works_and_keeps_the_ref():
    docker = FakeDocker()
    first = _backend(docker)
    await first.working_dir()
    attached = DockerWorkspaceBackend(docker, max_output_bytes=10, ref=first.ref)
    assert await attached.working_dir() == "/work"
    assert attached.ref == first.ref and docker.creates == 1


def test_construction_needs_exactly_one_of_spec_or_ref():
    with pytest.raises(ValueError):
        DockerWorkspaceBackend(FakeDocker(), max_output_bytes=10)
    with pytest.raises(ValueError):
        DockerWorkspaceBackend(
            FakeDocker(),
            max_output_bytes=10,
            spec=SPEC,
            ref=WorkspaceRef(provider=PROVIDER, id="x"),
        )
    with pytest.raises(ValueError):
        DockerWorkspaceBackend(
            FakeDocker(), max_output_bytes=10, ref=WorkspaceRef(provider="local", id="/tmp")
        )


@pytest.mark.asyncio
async def test_destroy_removes_the_container_and_tolerates_it_being_gone():
    docker = FakeDocker()
    backend = _backend(docker)
    await backend.working_dir()
    await backend.destroy()
    assert _only_container(docker).removed
    await backend.destroy()


# ---------------------------------------------------------------------------
# Commands: argv only, the right identity, the result
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_execs_the_argv_through_the_fixed_wrapper_as_the_session_user():
    docker = FakeDocker([Command([(1, b"out"), (2, b"err")], exit_code=7)])
    backend = _backend(docker)
    result = await backend.run(["printf", "%s", "a b; $(x)"], env={"K": "v"})
    assert (result.exit_code, result.stdout, result.stderr) == (7, "out", "err")
    (execution,) = _only_container(docker).execs
    assert execution["cmd"] == [*docker_backend._ARGV_WRAPPER, "printf", "%s", "a b; $(x)"]
    assert execution["user"] == USER
    assert execution["workdir"] == "/work"
    assert execution["stdin"] is False and execution["tty"] is False
    assert "privileged" not in execution
    assert execution["environment"]["K"] == "v"


@pytest.mark.asyncio
async def test_the_kill_marker_cannot_be_overridden_by_the_caller():
    docker = FakeDocker([Command()])
    backend = _backend(docker)
    await backend.run(["true"], env={"COLLHIVE_EXEC_ID": "spoofed"})
    marker = _only_container(docker).execs[0]["environment"]["COLLHIVE_EXEC_ID"]
    assert marker != "spoofed" and len(marker) == 32


@pytest.mark.asyncio
async def test_shell_mode_runs_sh_c_inside_the_sandbox():
    docker = FakeDocker([Command()])
    backend = _backend(docker)
    await backend.run("echo hi | wc -c", shell=True)
    cmd = _only_container(docker).execs[0]["cmd"]
    assert cmd[len(docker_backend._ARGV_WRAPPER) :] == ["/bin/sh", "-c", "echo hi | wc -c"]


@pytest.mark.asyncio
async def test_command_form_must_match_shell():
    backend = _backend(FakeDocker())
    with pytest.raises(TypeError):
        await backend.run("true")
    with pytest.raises(TypeError):
        await backend.run(["true"], shell=True)
    with pytest.raises(TypeError):
        await backend.run(["echo", 1])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        await backend.run([])
    with pytest.raises(ValueError):
        await backend.run(["true"], timeout=0)


@pytest.mark.asyncio
async def test_undecodable_bytes_are_replaced():
    docker = FakeDocker([Command([(1, b"\xff"), (2, b"\xfe")])])
    result = await _backend(docker).run(["x"])
    assert (result.stdout, result.stderr) == ("�", "�")


# ---------------------------------------------------------------------------
# The output cap: counted while reading, killed at the cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_endless_output_is_killed_at_the_cap_and_keeps_the_beginning():
    command = Command([(1, b"o" * 300), (2, b"e" * 300)], endless=True, exits="on_kill")
    docker = FakeDocker([command])
    backend = _backend(docker, cap=1000)
    with pytest.raises(WorkspaceOutputLimitError) as exc_info:
        await backend.run(["yes"])
    error = exc_info.value
    assert error.limit == 1000
    assert len(error.stdout) + len(error.stderr) == 1000
    # o300, e300, o300, then only 100 of the next e300 fit.
    assert error.stdout == "o" * 600 and error.stderr == "e" * 400
    container = _only_container(docker)
    marker = container.execs[0]["environment"]["COLLHIVE_EXEC_ID"]
    assert _kills(container) == [marker], "the command is killed at the cap"
    # Reading stopped at the cap: the endless stream was not drained.
    assert command.reads == 4


@pytest.mark.asyncio
async def test_output_exactly_at_the_cap_is_a_normal_result():
    docker = FakeDocker([Command([(1, b"x" * 10)])])
    result = await _backend(docker, cap=10).run(["x"])
    assert result.stdout == "x" * 10
    assert _kills(_only_container(docker)) == []


@pytest.mark.asyncio
async def test_the_reaper_runs_as_the_session_user_with_the_fixed_script():
    docker = FakeDocker([Command([(1, b"x" * 50)], endless=True, exits="on_kill")])
    with pytest.raises(WorkspaceOutputLimitError):
        await _backend(docker, cap=10).run(["x"])
    (reap,) = _reaps(_only_container(docker))
    assert reap["cmd"][:3] == ["/bin/sh", "-c", docker_backend._REAP_SCRIPT]
    assert reap["user"] == USER
    # It carries its own marker, and spares it (its first argument).
    assert reap["cmd"][4] == reap["environment"]["COLLHIVE_EXEC_ID"]


@pytest.mark.asyncio
async def test_the_reaper_spares_commands_still_in_flight():
    stopped = Command([(1, b"x" * 50)], endless=True, exits="on_kill")
    running = Command(exits="on_kill")
    docker = FakeDocker([running, stopped])
    backend = _backend(docker, cap=10)
    other = asyncio.ensure_future(backend.run(["sleep", "60"]))
    await asyncio.sleep(0.05)
    with pytest.raises(WorkspaceOutputLimitError):
        await backend.run(["yes"])
    container = _only_container(docker)
    running_marker = container.execs[0]["environment"]["COLLHIVE_EXEC_ID"]
    stopped_marker = container.execs[1]["environment"]["COLLHIVE_EXEC_ID"]
    assert _kills(container) == [stopped_marker]
    assert running_marker in _reaps(container)[0]["cmd"][5:]
    assert not running.killed.is_set()
    other.cancel()
    with pytest.raises(asyncio.CancelledError):
        await other


# ---------------------------------------------------------------------------
# A stop that cannot be cleaned up destroys the sandbox
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_survivors_after_the_reaper_destroy_the_sandbox():
    """The reaper exits 3 when something survived (e.g. a fork bomb)."""
    docker = FakeDocker([Command([(1, b"partial")], exits="on_kill")])
    backend = _backend(docker)
    await backend.working_dir()
    container = _only_container(docker)
    container.reaper_exit = 3
    with pytest.raises(SandboxDestroyedError) as exc_info:
        await backend.run(["sleep", "3600"], timeout=0.1)
    assert exc_info.value.stdout == "partial"
    assert isinstance(exc_info.value, WorkspaceUnavailableError)
    assert container.removed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        DockerError(500, "OCI runtime exec failed: fork: resource temporarily unavailable"),
        DockerError(409, "container is not running"),
        TimeoutError(),
    ],
)
async def test_a_reaper_that_cannot_run_destroys_the_sandbox(failure):
    docker = FakeDocker([Command([(1, b"x" * 50)], endless=True, exits="on_kill")])
    backend = _backend(docker, cap=10)
    await backend.working_dir()
    container = _only_container(docker)
    container.reaper_raises = failure
    with pytest.raises(SandboxDestroyedError):
        await backend.run(["yes"])
    assert container.removed


@pytest.mark.asyncio
async def test_a_cancelled_command_whose_reaper_fails_destroys_the_sandbox():
    docker = FakeDocker([Command(exits="on_kill")])
    backend = _backend(docker)
    await backend.working_dir()
    container = _only_container(docker)
    container.reaper_exit = 3
    task = asyncio.ensure_future(backend.run(["sleep", "3600"]))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    assert container.removed


@pytest.mark.asyncio
async def test_a_clean_reap_keeps_the_sandbox():
    docker = FakeDocker([Command([(1, b"partial")], exits="on_kill")])
    backend = _backend(docker)
    with pytest.raises(WorkspaceTimeoutError):
        await backend.run(["sleep", "3600"], timeout=0.1)
    assert not _only_container(docker).removed


def test_the_reaper_refuses_to_run_outside_a_sandbox():
    """It sweeps every unspared process, so it must only ever run where PID 1
    is docker-init — never on a host."""
    script = docker_backend._REAP_SCRIPT
    assert '[ "$init" = docker-init ] || exit 4' in script
    assert script.index("exit 4") < script.index("kill -KILL")


# ---------------------------------------------------------------------------
# The timeout kills
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeout_kills_the_command_and_keeps_partial_output():
    command = Command([(1, b"partial")], exits="on_kill")
    docker = FakeDocker([command])
    with pytest.raises(WorkspaceTimeoutError) as exc_info:
        await _backend(docker).run(["sleep", "3600"], timeout=0.1)
    assert exc_info.value.stdout == "partial"
    container = _only_container(docker)
    assert _kills(container) == [container.execs[0]["environment"]["COLLHIVE_EXEC_ID"]]
    assert command.killed.is_set()


@pytest.mark.asyncio
async def test_no_timeout_means_no_kill():
    docker = FakeDocker([Command([(1, b"done")])])
    result = await _backend(docker).run(["x"], timeout=None)
    assert result.stdout == "done"
    assert _kills(_only_container(docker)) == []


@pytest.mark.asyncio
async def test_cancellation_kills_the_command():
    command = Command(exits="on_kill")
    docker = FakeDocker([command])
    backend = _backend(docker)
    task = asyncio.ensure_future(backend.run(["sleep", "3600"]))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    assert command.killed.is_set()


# ---------------------------------------------------------------------------
# Exit detection and a gone environment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_background_child_holding_the_pipe_does_not_hang_a_finished_command():
    docker = FakeDocker([Command([(1, b"done")], exits="now", hold_open=True)])
    result = await asyncio.wait_for(_backend(docker).run(["sh", "-c", "x & echo done"]), 2)
    assert (result.exit_code, result.stdout) == (0, "done")


@pytest.mark.asyncio
async def test_a_removed_container_is_unavailable_on_exec():
    docker = FakeDocker()
    backend = _backend(docker)
    await backend.working_dir()
    _only_container(docker).removed = True
    with pytest.raises(WorkspaceUnavailableError):
        await backend.run(["true"])


@pytest.mark.asyncio
async def test_a_container_removed_during_the_command_is_unavailable():
    command = Command(exits="on_kill")
    docker = FakeDocker([command])
    backend = _backend(docker)
    task = asyncio.ensure_future(backend.run(["sleep", "3600"]))
    await asyncio.sleep(0.05)
    container = _only_container(docker)
    container.removed = True  # `docker rm -f`: the exec ends with the container
    command.killed.set()
    with pytest.raises(WorkspaceUnavailableError):
        await task


@pytest.mark.asyncio
async def test_a_signal_exit_in_a_live_container_is_a_normal_result():
    docker = FakeDocker([Command(exit_code=143, exits="now")])
    result = await _backend(docker).run(["x"])
    assert result.exit_code == 143


@pytest.mark.asyncio
async def test_a_missing_image_is_a_clear_error():
    class NoImage(FakeContainers):
        async def create(self, *, config):
            raise DockerError(404, "No such image: collhive-env/env-1:abc123")

    docker = FakeDocker()
    docker.containers = NoImage(docker)
    with pytest.raises(WorkspaceError, match="not on the Docker host"):
        await _backend(docker).working_dir()


@pytest.mark.asyncio
async def test_no_command_starts_while_the_reaper_runs():
    """Found on a real daemon: a command started after the reaper took its
    snapshot of what is in flight is not spared, so it counted as a survivor
    and the sandbox was destroyed. New commands now wait for the reaper."""
    stopped = Command([(1, b"x" * 50)], endless=True, exits="on_kill")
    docker = FakeDocker([stopped, Command([(1, b"later")])])
    backend = _backend(docker, cap=10)
    await backend.working_dir()
    container = _only_container(docker)
    container.reaper_delay = 0.2
    capped = asyncio.ensure_future(backend.run(["yes"]))
    while not _reaps(container):
        await asyncio.sleep(0.005)
    later = await backend.run(["echo", "later"])  # started mid-reap
    with pytest.raises(WorkspaceOutputLimitError):
        await capped
    assert later.stdout == "later"
    assert container.events == ["cmd", "reap", "reap-done", "cmd"], (
        "the second command waited for the reaper"
    )
    assert not container.removed


@pytest.mark.asyncio
async def test_a_feed_ends_as_soon_as_the_command_stops_reading():
    """The write script refusing early (here: exit 121,
    a directory) must end the feed at once, not block on a full pipe until
    the timeout and a reap."""
    docker = FakeDocker([Command(exit_code=121, exits="now")])
    backend = _backend(docker)
    result = await asyncio.wait_for(
        backend._run(
            ["sh", "-c", "exit 121"],
            env=None,
            timeout=60,
            max_output=1024,
            stdin_data=b"x" * (4 * 1024 * 1024),
        ),
        5,
    )
    assert result.exit_code == 121
    assert _reaps(_only_container(docker)) == []
