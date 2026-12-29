"""Egress for internet-enabled sandboxes on a REAL Docker daemon.

What runs where:

- **The egress proxy** runs as a container — the real
  `python -m backend.egress_proxy`, from this worktree's `backend/` — on the
  base image (`debian:trixie-slim`), with this host's own Python
  interpreter, standard library and the few shared libraries it links
  bind-mounted read-only (no image is built or pulled for it). It runs as
  the backend image's uid 10001, read-only, every capability dropped,
  no-new-privileges, on a test `egress` bridge network of its own, labelled
  `collhive.egress_proxy=true` — the compose service's shape.
- **The sandboxes** are created by the real `SandboxService` over the real
  `DockerHandle`, from the base image tagged as a test environment image, so
  the per-sandbox network lifecycle is the production code's.

Per-sandbox rules: the runner writes a rules file into a
host directory the proxy container mounts read-only (the compose volume's
shape), and the tests show an `allowlist` sandbox reaching a TCP server at a
listed `host:port` and nothing else (an unlisted port, an unlisted host, a
listed host whose address is inside a Docker network), a lost file refusing
everything until the sweep rebuilds it, and (with proxychains4 in a test
image, built through apt; skipped offline) the non-HTTP client.

It shows: a sandbox on its own network reaches the proxy by its alias
(`HTTP_PROXY` set), and the proxy refuses private targets (the Docker
gateway, cloud metadata, its own address); two internet-enabled sandboxes
cannot reach each other (a reachable-but-closed port is the positive
control); a sandbox cannot reach the Docker host on its network (a plain
internal network can, as the control shows); a sandbox without internet
access has no network at all; removal takes the network along. Reaching
the real internet is tried last and skips when offline.

Skips cleanly when no Docker daemon is reachable, the base image is absent,
or this host's Python cannot run inside the base image (a host that is not
Debian trixie). Every container, network and image tag it creates is
removed at teardown.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import socket
import socketserver
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import uuid
from collections.abc import AsyncIterator
from ipaddress import IPv4Network, ip_address, ip_network
from pathlib import Path

import aiodocker
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    ENVIRONMENT_LABEL_RUNNER_ID,
    SANDBOX_CREATE_GRACE_SECONDS,
)
from backend.sandbox_runner.config import EgressSettings, resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.sandboxes import SandboxService, sandbox_image_tag
from backend.sandbox_runner.schemas import CreateSandboxRequest, EgressRefusals

_REPO_BACKEND = Path(__file__).resolve().parents[2]
_PROXY_PORT = 3128


def _host_python_mounts() -> tuple[list[str], dict[str, str]] | None:
    """Bind mounts that run this host's Python inside the base image."""
    python = os.path.realpath(sys.executable)
    stdlib = sysconfig.get_paths()["stdlib"]
    try:
        import dotenv
    except ImportError:  # pragma: no cover - a dev dependency of this repo
        return None
    try:
        ldd = subprocess.run(["ldd", python], capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    binds = [
        f"{python}:/usr/local/bin/python3:ro",
        f"{stdlib}:{stdlib}:ro",
        f"{Path(dotenv.__file__).parent}:/opt/site/dotenv:ro",
        f"{_REPO_BACKEND}:/app/backend:ro",
    ]
    for line in ldd.splitlines():
        # "libexpat.so.1 => /lib/x86_64-linux-gnu/libexpat.so.1 (0x...)"
        name, arrow, rest = line.strip().partition(" => ")
        if not arrow or name.startswith(("libc.so", "ld-linux")):
            continue
        path = rest.split(" ", 1)[0]
        if path.startswith("/"):
            binds.append(f"{os.path.realpath(path)}:/opt/hostlib/{name}:ro")
    env = {
        "PYTHONPATH": "/app:/opt/site",
        "LD_LIBRARY_PATH": "/opt/hostlib",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if not stdlib.startswith("/usr/"):
        # A relocatable build (uv's standalone Python): it finds its standard
        # library next to its binary or under a compiled-in prefix, neither of
        # which exists in the container. Mount the whole installation where
        # it is on the host and name it.
        binds.append(f"{sys.base_prefix}:{sys.base_prefix}:ro")
        env["PYTHONHOME"] = sys.base_prefix
    return binds, env


async def _prepare() -> str | None:
    handle = DockerHandle(resolve_docker_host())
    try:
        if not await handle.reachable():
            return "no Docker daemon reachable (run under `sg docker` or set DOCKER_HOST)"
        docker = handle.client()
        try:
            await docker.images.inspect(DEFAULT_ENVIRONMENT_BASE_IMAGE)
        except DockerError:
            return f"base image {DEFAULT_ENVIRONMENT_BASE_IMAGE} is not on this host"
        if _host_python_mounts() is None:
            return "this host's Python cannot be mounted into the base image"
        return None
    finally:
        await handle.aclose()


_SKIP_REASON = asyncio.run(_prepare())
if _SKIP_REASON is not None:
    pytest.skip(_SKIP_REASON, allow_module_level=True)


_HOST_NAME = "lan-target.test"

# `host:port` and `ip:port` entries (a destination that may be private) are a SERVICE's: a
# workspace's rule names public hosts only and the runner refuses such an entry. A service
# sandbox has NO proxy variables in its environment (a call reaches the proxy through the
# proxychains config the runner writes, by the proxy's address on the sandbox's network):
# `Egress.bash` gives the scripts that same address as HTTP_PROXY, as an IP literal.
SERVICE_SANDBOX = {"max_concurrent_calls": 1}


def _host_lan_ip() -> str | None:
    """This host's private address on its default route (a target that is
    not on any Docker network), or None when it has none."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("10.255.255.255", 1))
        address = probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()
    return address if ip_address(address).is_private else None


class Egress:
    """One test's world: the egress network, the proxy, the runner service."""

    def __init__(
        self, docker: aiodocker.Docker, tag: str, rules_dir: Path, reports_dir: Path
    ) -> None:
        self.docker = docker
        self.tag = tag
        self.rules_dir = rules_dir
        self.rules_file = rules_dir / "rules.json"
        self.reports_dir = reports_dir
        self.reports_file = reports_dir / "refusals.json"
        self.python_binds: list[str] = []
        self.python_env: dict[str, str] = {}
        self.egress_network = f"collhive-test-egress-{tag}"
        self.proxy_name = f"collhive-test-egress-proxy-{tag}"
        self.env_id = f"egress-test-{tag}"
        self.image_hash = "e" * 64
        self.image = sandbox_image_tag(self.env_id, self.image_hash)
        self.service: SandboxService | None = None
        self.now = time.time()
        self.sandboxes: list[str] = []
        self.proxy_urls: dict[str, str] = {}
        self.extra_containers: list[str] = []
        self.extra_networks: list[str] = []

    async def create(
        self, *, internet_access: bool, egress: dict | None = None, service: dict | None = None
    ) -> str:
        assert self.service is not None
        info = await self.service.create(
            CreateSandboxRequest.model_validate(
                {
                    "environment_id": self.env_id,
                    "definition_hash": self.image_hash,
                    "session_id": f"s-{uuid.uuid4().hex[:12]}",
                    "idle_ttl": 600,
                    "max_lifetime": 1200,
                    "internet_access": internet_access,
                    **({"egress": egress} if egress is not None else {}),
                    **({"service": service} if service is not None else {}),
                }
            )
        )
        self.sandboxes.append(info.sandbox_id)
        if service is not None:
            # The proxy's address on this sandbox's network, the one the runner wrote into the
            # sandbox's proxychains config.
            network = (await self.inspect(info.sandbox_id))["HostConfig"]["NetworkMode"]
            proxy_ip = await self.ip_on(self.proxy_name, network)
            self.proxy_urls[info.sandbox_id] = f"http://{proxy_ip}:{_PROXY_PORT}"
        return info.sandbox_id

    async def bash(self, sandbox_id: str, script: str, *args: str, timeout: float = 30):
        assert self.service is not None
        if sandbox_id in self.proxy_urls:
            script = f"export HTTP_PROXY={self.proxy_urls[sandbox_id]}\n{script}"
        return await self.service.exec(sandbox_id, ["bash", "-c", script, "bash", *args], timeout)

    async def inspect(self, container: str) -> dict:
        return (await self.docker.containers.get(container))._container

    async def ip_on(self, container: str, network: str) -> str:
        data = await self.inspect(container)
        return data["NetworkSettings"]["Networks"][network]["IPAddress"]

    async def proxy_logs(self) -> str:
        container = await self.docker.containers.get(self.proxy_name)
        return "".join(await container.log(stdout=True, stderr=True))


# Speak to the proxy where HTTP_PROXY points (the alias the runner set up):
# one request, the answer's status line. bash's /dev/tcp, so the base image
# needs nothing. $1 is the request line's target, $2 the method.
_PROXY_REQUEST = (
    "hp=${HTTP_PROXY#http://}\n"
    'exec 3<>"/dev/tcp/${hp%:*}/${hp##*:}" || exit 7\n'
    'printf \'%s %s HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n\' "${2:-CONNECT}" "$1" >&3\n'
    "IFS= read -r line <&3\n"
    'printf "%s" "${line%$\'\\r\'}"\n'
)

# Try a TCP connection; print what happened (the shell's own error text).
_TRY_TCP = 'timeout 5 bash -c "exec 3<>/dev/tcp/$1/$2" 2>&1 && echo CONNECTED || echo "rc=$?"'


@pytest_asyncio.fixture
async def egress() -> AsyncIterator[Egress]:
    async for world in _egress_world(DEFAULT_ENVIRONMENT_BASE_IMAGE):
        yield world


async def _egress_world(base_image: str) -> AsyncIterator[Egress]:
    docker = aiodocker.Docker(url=resolve_docker_host())
    # Where the runner writes the rules file; the proxy mounts it read-only
    # (mkdtemp is 0700: the proxy runs as another uid).
    rules_dir = Path(tempfile.mkdtemp(prefix="collhive-test-egress-rules-"))
    rules_dir.chmod(0o755)
    # Where the proxy writes its refusal report (read-write there, the runner reads it): a
    # directory the proxy's uid can write to.
    reports_dir = Path(tempfile.mkdtemp(prefix="collhive-test-egress-reports-"))
    reports_dir.chmod(0o777)
    world = Egress(docker, uuid.uuid4().hex[:10], rules_dir, reports_dir)
    mounts = _host_python_mounts()
    assert mounts is not None
    binds, python_env = mounts
    world.python_binds, world.python_env = binds, python_env
    lan_ip = _host_lan_ip()
    # Sandbox networks that already exist (another runner on this host):
    # teardown removes only the ones this test made, even if the code under
    # test (or a mutation of it) failed to.
    existing = {n["Name"] for n in _sandbox_networks(await docker.networks.list())}
    try:
        await docker.images.tag(
            base_image,
            repo=world.image.rsplit(":", 1)[0],
            tag=world.image_hash,
        )
        await docker.networks.create(
            {"Name": world.egress_network, "Labels": {"collhive.test": world.tag}}
        )
        proxy = await docker.containers.create(
            config={
                "Image": DEFAULT_ENVIRONMENT_BASE_IMAGE,
                "Cmd": ["python3", "-m", "backend.egress_proxy"],
                "WorkingDir": "/app",
                "User": "10001:10001",
                "Env": [
                    "PROCESS_ROLE=egress-proxy",
                    f"EGRESS_PROXY_BIND=0.0.0.0:{_PROXY_PORT}",
                    "LOG_DIR=/tmp/logs",
                    "LOG_LEVEL=INFO",
                    *(f"{k}={v}" for k, v in python_env.items()),
                ],
                "Labels": {"collhive.egress_proxy": "true", "collhive.test": world.tag},
                "HostConfig": {
                    "NetworkMode": world.egress_network,
                    "ReadonlyRootfs": True,
                    "CapDrop": ["ALL"],
                    "SecurityOpt": ["no-new-privileges"],
                    "Tmpfs": {"/tmp": "rw,nosuid,nodev,size=16m"},
                    "Binds": [
                        *binds,
                        f"{rules_dir}:/run/collhive-egress:ro",
                        f"{reports_dir}:/run/collhive-egress-reports",
                    ],
                    # A name for the host's own private address: a target OFF
                    # every Docker network, as a service on the LAN is.
                    "ExtraHosts": [f"{_HOST_NAME}:{lan_ip}"] if lan_ip else [],
                },
            },
            name=world.proxy_name,
        )
        await proxy.start()
        deadline = time.monotonic() + 30
        while "Egress proxy listening" not in await world.proxy_logs():
            if (
                time.monotonic() > deadline
                or not (await world.inspect(world.proxy_name))["State"]["Running"]
            ):
                pytest.fail(f"the proxy container did not start:\n{await world.proxy_logs()}")
            await asyncio.sleep(0.2)
        world.service = SandboxService(
            DockerHandle(resolve_docker_host()),
            runtime="runc",
            max_output_bytes=1024 * 1024,
            runner_id=f"test-{uuid.uuid4().hex[:8]}",
            egress=EgressSettings(
                proxy_container=world.proxy_name,
                proxy_url=f"http://egress-proxy:{_PROXY_PORT}",
                pool=IPv4Network("10.213.0.0/16"),
                rules_file=world.rules_file,
                reports_file=world.reports_file,
            ),
            clock=lambda: world.now,
        )
        yield world
    finally:
        if world.service is not None:
            for sandbox_id in world.sandboxes:
                with contextlib.suppress(Exception):
                    await world.service.remove(sandbox_id)
            with contextlib.suppress(Exception):
                await world.service.aclose()
        for name in [world.proxy_name, *world.extra_containers]:
            with contextlib.suppress(DockerError):
                await docker.containers.container(name).delete(force=True)
        leaked = [
            n["Name"]
            for n in _sandbox_networks(await docker.networks.list())
            if n["Name"] not in existing
            and world.service is not None
            and (n.get("Labels") or {}).get(ENVIRONMENT_LABEL_RUNNER_ID) == world.service.runner_id
        ]
        for name in [world.egress_network, *world.extra_networks, *leaked]:
            with contextlib.suppress(DockerError):
                await (await docker.networks.get(name)).delete()
        with contextlib.suppress(DockerError):
            await docker.images.delete(world.image)
        await docker.close()
        shutil.rmtree(rules_dir, ignore_errors=True)
        shutil.rmtree(reports_dir, ignore_errors=True)


def _sandbox_networks(networks: list[dict]) -> list[dict]:
    return [n for n in networks if "collhive.sandbox_network" in (n.get("Labels") or {})]


def _own_sandbox_networks(egress: Egress, networks: list[dict]) -> list[dict]:
    """The sandbox networks of THIS test's runner. Another test's runner on the same daemon makes
    and removes its own meanwhile, so a daemon-wide listing never compares equal twice."""
    assert egress.service is not None
    return [
        n
        for n in _sandbox_networks(networks)
        if (n.get("Labels") or {}).get(ENVIRONMENT_LABEL_RUNNER_ID) == egress.service.runner_id
    ]


@pytest.mark.asyncio
async def test_a_sandbox_reaches_the_proxy_and_the_proxy_refuses_private_targets(egress):
    sandbox_id = await egress.create(internet_access=True)
    data = await egress.inspect(sandbox_id)
    [network_name] = data["NetworkSettings"]["Networks"]
    assert network_name.startswith("collhive-sandbox-")
    assert f"HTTP_PROXY=http://egress-proxy:{_PROXY_PORT}" in data["Config"]["Env"]
    network = await (await egress.docker.networks.get(network_name)).show()
    assert network["Internal"] is True
    assert set(network["Containers"]) == {
        sandbox_id,
        (await egress.inspect(egress.proxy_name))["Id"],
    }

    egress_net = await (await egress.docker.networks.get(egress.egress_network)).show()
    gateway = egress_net["IPAM"]["Config"][0]["Gateway"]
    proxy_own = await egress.ip_on(egress.proxy_name, egress.egress_network)
    for target in (f"{gateway}:443", "169.254.169.254:80", f"{proxy_own}:443", "10.0.0.1:443"):
        result = await egress.bash(sandbox_id, _PROXY_REQUEST, target)
        assert result.outcome == "completed", result
        assert result.stdout == "HTTP/1.1 403 Forbidden", (target, result)
    # A port outside the allowlist is refused too.
    result = await egress.bash(sandbox_id, _PROXY_REQUEST, "example.com:22")
    assert result.stdout == "HTTP/1.1 403 Forbidden"

    logs = await egress.proxy_logs()
    assert f'"host": "{gateway}"' in logs and '"decision": "refused_address"' in logs
    assert '"decision": "refused_port"' in logs

    # Removal takes the network along, and the proxy's endpoint with it.
    assert await egress.service.remove(sandbox_id) is True
    remaining = await egress.docker.networks.list(filters={"name": [network_name]})
    assert [n for n in remaining if n["Name"] == network_name] == []
    proxy_networks = (await egress.inspect(egress.proxy_name))["NetworkSettings"]["Networks"]
    assert set(proxy_networks) == {egress.egress_network}


@pytest.mark.asyncio
async def test_the_sweep_removes_an_orphaned_network_on_a_real_daemon(egress):
    """A sandbox removed behind the runner's back (a crash between the two
    removals) leaves its network; the sweep takes it, proxy endpoint first."""
    kept = await egress.create(internet_access=True)
    orphaned = await egress.create(internet_access=True)
    [kept_net] = (await egress.inspect(kept))["NetworkSettings"]["Networks"]
    [orphan_net] = (await egress.inspect(orphaned))["NetworkSettings"]["Networks"]
    await egress.docker.containers.container(orphaned).delete(force=True)
    assert await egress.service.sweep_networks() == []  # younger than the grace
    egress.now += SANDBOX_CREATE_GRACE_SECONDS
    assert await egress.service.sweep_networks() == [orphan_net.removeprefix("collhive-sandbox-")]
    names = {n["Name"] for n in await egress.docker.networks.list()}
    assert orphan_net not in names and kept_net in names
    proxy_networks = (await egress.inspect(egress.proxy_name))["NetworkSettings"]["Networks"]
    assert set(proxy_networks) == {egress.egress_network, kept_net}


@pytest.mark.asyncio
async def test_a_recreated_proxy_is_reattached_by_the_sweep(egress):
    """`docker compose up -d` recreates the proxy (an upgrade), and
    the new container is on its `egress` network only — running sandboxes
    lose their way out until the sweep re-attaches it."""
    sandbox_id = await egress.create(internet_access=True)
    before = await egress.bash(sandbox_id, _PROXY_REQUEST, "10.0.0.1:443")
    assert before.stdout == "HTTP/1.1 403 Forbidden"

    old = await egress.inspect(egress.proxy_name)
    config, host = old["Config"], old["HostConfig"]
    await egress.docker.containers.container(egress.proxy_name).delete(force=True)
    new = await egress.docker.containers.create(
        config={
            "Image": config["Image"],
            "Cmd": config["Cmd"],
            "WorkingDir": config["WorkingDir"],
            "User": config["User"],
            "Env": config["Env"],
            "Labels": config["Labels"],
            "HostConfig": {
                key: host[key]
                for key in (
                    "NetworkMode",
                    "ReadonlyRootfs",
                    "CapDrop",
                    "SecurityOpt",
                    "Tmpfs",
                    "Binds",
                )
            },
        },
        name=egress.proxy_name,
    )
    await new.start()
    deadline = time.monotonic() + 30
    while "Egress proxy listening" not in await egress.proxy_logs():
        assert time.monotonic() < deadline, await egress.proxy_logs()
        await asyncio.sleep(0.2)
    cut_off = await egress.bash(sandbox_id, _PROXY_REQUEST, "10.0.0.1:443")
    assert cut_off.stdout != "HTTP/1.1 403 Forbidden", cut_off  # no proxy on its network

    await egress.service.sweep_networks()
    [network_name] = (await egress.inspect(sandbox_id))["NetworkSettings"]["Networks"]
    proxy_networks = (await egress.inspect(egress.proxy_name))["NetworkSettings"]["Networks"]
    assert network_name in proxy_networks
    after = await egress.bash(sandbox_id, _PROXY_REQUEST, "10.0.0.1:443")
    assert after.stdout == "HTTP/1.1 403 Forbidden", after


@pytest.mark.asyncio
async def test_two_internet_enabled_sandboxes_cannot_reach_each_other(egress):
    first = await egress.create(internet_access=True)
    second = await egress.create(internet_access=True)
    [first_net] = (await egress.inspect(first))["NetworkSettings"]["Networks"]
    [second_net] = (await egress.inspect(second))["NetworkSettings"]["Networks"]
    assert first_net != second_net
    second_ip = await egress.ip_on(second, second_net)
    proxy_on_first = await egress.ip_on(egress.proxy_name, first_net)

    # Positive control: the method detects a reachable host — the proxy, on
    # the first sandbox's own network, answers a closed port with a refusal.
    control = await egress.bash(first, _TRY_TCP, proxy_on_first, "9")
    assert "Connection refused" in control.stdout, control
    # The second sandbox is not reachable at all: no route to its network.
    probe = await egress.bash(first, _TRY_TCP, second_ip, "9")
    assert "CONNECTED" not in probe.stdout and "Connection refused" not in probe.stdout, probe
    assert "unreachable" in probe.stdout.lower() or "rc=124" in probe.stdout, probe
    # Nor through the proxy: a sandbox address is private.
    via_proxy = await egress.bash(first, _PROXY_REQUEST, f"{second_ip}:443")
    assert via_proxy.stdout == "HTTP/1.1 403 Forbidden"


@pytest.mark.asyncio
async def test_a_sandbox_cannot_reach_the_docker_host_on_its_network(egress):
    """The per-sandbox bridge carries no host address (inhibit_ipv4). The
    control: on a plain internal network, the host answers on the gateway."""
    listener = socket.socket()
    listener.bind(("0.0.0.0", 0))
    listener.listen(8)
    port = str(listener.getsockname()[1])
    try:
        control_net = f"collhive-test-internal-{egress.tag}"
        egress.extra_networks.append(control_net)
        await egress.docker.networks.create(
            {
                "Name": control_net,
                "Internal": True,
                "Labels": {"collhive.test": egress.tag},
                "IPAM": {"Config": [{"Subnet": "10.214.250.0/29"}]},
            }
        )
        control_name = f"collhive-test-control-{egress.tag}"
        egress.extra_containers.append(control_name)
        control = await egress.docker.containers.create(
            config={
                "Image": DEFAULT_ENVIRONMENT_BASE_IMAGE,
                "Cmd": ["bash", "-c", _TRY_TCP, "bash", "10.214.250.1", port],
                "HostConfig": {"NetworkMode": control_net},
                "Labels": {"collhive.test": egress.tag},
            },
            name=control_name,
        )
        await control.start()
        await control.wait(timeout=30)
        control_out = "".join(await control.log(stdout=True, stderr=True))
        if "CONNECTED" not in control_out:
            pytest.skip(f"the host does not answer even a plain internal network: {control_out}")

        sandbox_id = await egress.create(internet_access=True)
        [network_name] = (await egress.inspect(sandbox_id))["NetworkSettings"]["Networks"]
        network = await (await egress.docker.networks.get(network_name)).show()
        subnet = ip_network(network["IPAM"]["Config"][0]["Subnet"])
        first_host = str(next(subnet.hosts()))
        probe = await egress.bash(sandbox_id, _TRY_TCP, first_host, port)
        assert "CONNECTED" not in probe.stdout, probe
    finally:
        listener.close()


@pytest.mark.asyncio
async def test_a_sandbox_without_internet_access_has_no_network(egress):
    before = _own_sandbox_networks(egress, await egress.docker.networks.list())
    sandbox_id = await egress.create(internet_access=False)
    data = await egress.inspect(sandbox_id)
    assert data["HostConfig"]["NetworkMode"] == "none"
    assert "HTTP_PROXY" not in " ".join(data["Config"]["Env"])
    interfaces = await egress.bash(sandbox_id, "ls /sys/class/net")
    assert interfaces.stdout.split() == ["lo"]
    probe = await egress.bash(sandbox_id, _TRY_TCP, "1.1.1.1", "443")
    assert "CONNECTED" not in probe.stdout
    assert _own_sandbox_networks(egress, await egress.docker.networks.list()) == before


@pytest.mark.asyncio
async def test_the_internet_is_reached_through_the_proxy_when_online(egress):
    sandbox_id = await egress.create(internet_access=True)
    tunnel = await egress.bash(sandbox_id, _PROXY_REQUEST, "example.com:443")
    if tunnel.stdout != "HTTP/1.1 200 Connection Established":
        pytest.skip(f"offline, or example.com unreachable from here: {tunnel.stdout!r}")
    # Plain HTTP: the origin closes after its answer, so the connection's log
    # line is written now (a tunnel's is written when it closes).
    plain = await egress.bash(sandbox_id, _PROXY_REQUEST, "http://example.com/", "GET")
    assert plain.stdout.startswith("HTTP/1.1 "), plain
    deadline = time.monotonic() + 20
    while True:
        lines = [
            json.loads(line)
            for line in (await egress.proxy_logs()).splitlines()
            if line.startswith("{")
        ]
        done = [r for r in lines if r.get("kind") == "http" and r.get("host") == "example.com"]
        if done or time.monotonic() > deadline:
            break
        await asyncio.sleep(0.2)
    [record] = done
    assert record["decision"].startswith("allowed_") and record["port"] == 80
    assert ip_address(record["ip"]).is_global


# --- per-sandbox allowlists -------------------------------------


class _Echo(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.wfile.write(b"ECHO:" + self.rfile.readline())


@contextlib.contextmanager
def _host_echo_server():
    """A TCP server on this host's own private address (not on a Docker
    network): what a service on the LAN is, to the proxy."""
    address = _host_lan_ip()
    if address is None:
        pytest.skip("this host has no private address on its default route")
    server = socketserver.ThreadingTCPServer((address, 0), _Echo)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield address, server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


# CONNECT through the proxy named by HTTP_PROXY, then talk raw over the tunnel
# (a non-HTTP protocol): $1 = host:port. Prints the status line, then the
# first line the far end answers to "hi".
_TUNNEL = (
    "hp=${HTTP_PROXY#http://}\n"
    'exec 3<>"/dev/tcp/${hp%:*}/${hp##*:}" || exit 7\n'
    "printf 'CONNECT %s HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n' \"$1\" >&3\n"
    "IFS= read -r line <&3\n"
    'printf "%s" "${line%$\'\\r\'}"\n'
    'case "$line" in *" 200 "*) IFS= read -r _ <&3\n'
    "printf 'hi\\n' >&3\n"
    "IFS= read -r answer <&3\n"
    "printf ' %s' \"${answer%$'\\r'}\";; esac\n"
)


async def _proxy_decisions(egress: Egress) -> list[dict]:
    return [
        json.loads(line)
        for line in (await egress.proxy_logs()).splitlines()
        if line.startswith("{") and '"egress connection"' in line
    ]


async def _require_listed_reachable(egress: Egress, sandbox_id: str, target: str) -> None:
    """The listed destination answers through the proxy, or the test says why not. It SKIPS only
    when the proxy allowed the tunnel and could not connect (502/504: this host does not let a
    container reach its own address); anything else, an empty or unexpected answer included,
    FAILS with what came back (the sandbox did not reach the proxy, or the rule refused it)."""
    control = await egress.bash(sandbox_id, _PROXY_REQUEST, "10.0.0.1:443")
    assert control.stdout == "HTTP/1.1 403 Forbidden", f"no answer from the proxy: {control}"
    answer = await egress.bash(sandbox_id, _PROXY_REQUEST, target)
    if answer.stdout.startswith("HTTP/1.1 200"):
        return
    if answer.stdout.startswith(("HTTP/1.1 502", "HTTP/1.1 504")):
        pytest.skip(f"this host does not let a container reach its own address: {answer}")
    pytest.fail(f"the listed destination {target} was not reached through the proxy: {answer}")


async def _docker_network_target(egress: Egress, port: int = 7777) -> tuple[str, str]:
    """A TCP echo server in a container on a Docker network the proxy is
    connected to (CollHive's own Postgres, in the product): its DNS alias and
    address."""
    network = f"collhive-test-target-{egress.tag}"
    egress.extra_networks.append(network)
    await egress.docker.networks.create({"Name": network, "Labels": {"collhive.test": egress.tag}})
    name = f"collhive-test-target-{egress.tag}"
    egress.extra_containers.append(name)
    script = (
        "import socketserver\n"
        "class H(socketserver.StreamRequestHandler):\n"
        "    def handle(self): self.wfile.write(b'ECHO:' + self.rfile.readline())\n"
        "socketserver.ThreadingTCPServer.allow_reuse_address = True\n"
        f"socketserver.ThreadingTCPServer(('0.0.0.0', {port}), H).serve_forever()\n"
    )
    container = await egress.docker.containers.create(
        config={
            "Image": DEFAULT_ENVIRONMENT_BASE_IMAGE,
            "Cmd": ["python3", "-c", script],
            "User": "10001:10001",
            "Env": [f"{k}={v}" for k, v in egress.python_env.items()],
            "Labels": {"collhive.test": egress.tag},
            "HostConfig": {"NetworkMode": network, "Binds": egress.python_binds},
            "NetworkingConfig": {"EndpointsConfig": {network: {"Aliases": ["db-target"]}}},
        },
        name=name,
    )
    await container.start()
    await (await egress.docker.networks.get(network)).connect(
        {
            "Container": egress.proxy_name,
            "EndpointConfig": {"Aliases": []},
        }
    )
    await asyncio.sleep(1.0)
    return "db-target", await egress.ip_on(name, network)


@pytest.mark.asyncio
async def test_an_allowlist_sandbox_reaches_only_its_listed_destinations(egress):
    with _host_echo_server() as (host_ip, host_port):
        sandbox_id = await egress.create(
            internet_access=True,
            egress={
                "kind": "allowlist",
                "entries": [
                    f"{_HOST_NAME}:{host_port}",
                    "docker-net.test:7777",
                    "*.public-only.test",
                ],
            },
            service=SERVICE_SANDBOX,
        )
        document = json.loads(egress.rules_file.read_text())
        [(subnet, rule)] = document["rules"].items()
        assert rule["entries"] == [
            f"{_HOST_NAME}:{host_port}",
            "docker-net.test:7777",
            "*.public-only.test",
        ]
        assert "10.213.0.0/16" in document["denied_networks"]
        if ip_address(host_ip) in [ip_network(n) for n in document["denied_networks"]]:
            pytest.skip("this host's address is inside a Docker network on it")

        # 1. A listed host:port on a private address: the tunnel opens and the
        #    far end answers (non-HTTP bytes through the CONNECT).
        await _require_listed_reachable(egress, sandbox_id, f"{_HOST_NAME}:{host_port}")
        listed = await egress.bash(sandbox_id, _TUNNEL, f"{_HOST_NAME}:{host_port}")
        assert listed.stdout == "HTTP/1.1 200 Connection Established ECHO:hi", listed

        # 2. The same host, a port nobody listed.
        other_port = await egress.bash(sandbox_id, _TUNNEL, f"{_HOST_NAME}:{host_port + 1}")
        assert other_port.stdout == "HTTP/1.1 403 Forbidden", other_port
        # 3. A host nobody listed (even at the listed address and port).
        unlisted_host = await egress.bash(sandbox_id, _TUNNEL, f"{host_ip}:{host_port}")
        assert unlisted_host.stdout == "HTTP/1.1 403 Forbidden", unlisted_host
        unlisted_name = await egress.bash(sandbox_id, _TUNNEL, f"elsewhere.test:{host_port}")
        assert unlisted_name.stdout == "HTTP/1.1 403 Forbidden", unlisted_name
        # 4. A port-less wildcard entry is 80/443 only.
        wrong_port = await egress.bash(sandbox_id, _TUNNEL, f"a.public-only.test:{host_port}")
        assert wrong_port.stdout == "HTTP/1.1 403 Forbidden", wrong_port

    decisions = {(d["host"], d["port"]): d["decision"] for d in await _proxy_decisions(egress)}
    assert decisions[(_HOST_NAME, host_port)].startswith("allowed_")
    assert decisions[(_HOST_NAME, host_port + 1)] == "refused_destination"
    assert decisions[(host_ip, host_port)] == "refused_destination"
    assert decisions[("a.public-only.test", host_port)] == "refused_destination"


@pytest.mark.asyncio
async def test_a_listed_host_inside_a_docker_network_is_still_refused(egress):
    """`denied_networks`: CollHive's own networks (its Postgres) are unreachable
    even when an admin lists them, by name or by address. The proxy is on
    that network, so only the rule keeps the sandbox out."""
    _alias, docker_ip = await _docker_network_target(egress)
    sandbox_id = await egress.create(
        internet_access=True,
        egress={"kind": "allowlist", "entries": [f"{docker_ip}:7777", "db-target:7777"]},
        service=SERVICE_SANDBOX,
    )
    document = json.loads(egress.rules_file.read_text())
    target_net = await (
        await egress.docker.networks.get(f"collhive-test-target-{egress.tag}")
    ).show()
    assert target_net["IPAM"]["Config"][0]["Subnet"] in document["denied_networks"]
    for target in (f"{docker_ip}:7777", "db-target:7777"):
        refused = await egress.bash(sandbox_id, _TUNNEL, target)
        assert refused.stdout == "HTTP/1.1 403 Forbidden", (target, refused)
    decisions = {(d["host"], d["port"]): d["decision"] for d in await _proxy_decisions(egress)}
    assert decisions[(docker_ip, 7777)] == "refused_address"
    assert decisions[("db-target", 7777)] == "refused_address"


@pytest.mark.asyncio
async def test_a_public_web_sandbox_is_unchanged_and_refuses_listed_style_targets(egress):
    sandbox_id = await egress.create(internet_access=True)
    [(subnet, rule)] = json.loads(egress.rules_file.read_text())["rules"].items()
    assert rule == {"kind": "public_web"}
    # Private address, non-allowed port: both still refused, as before.
    private = await egress.bash(sandbox_id, _TUNNEL, "10.0.0.1:443")
    assert private.stdout == "HTTP/1.1 403 Forbidden"
    port = await egress.bash(sandbox_id, _TUNNEL, "example.com:5432")
    assert port.stdout == "HTTP/1.1 403 Forbidden"
    assert ip_network(subnet).prefixlen == 29


@pytest.mark.asyncio
async def test_a_workspace_site_list_refuses_other_hosts_and_reports_them(egress):
    """A workspace (an environment sandbox) with a site list: its rule is public-only and carries
    the workspace's report key; a host off the list is refused and shows up in the report the
    runner serves, a listed one that resolves inside a Docker or LAN network is still refused and
    never counted (it is on the list), and the real internet is reached for a listed host only
    when online."""
    sandbox_id = await egress.create(
        internet_access=True,
        egress={"kind": "allowlist", "entries": ["example.com", "*.example.net", _HOST_NAME]},
    )
    [(_subnet, rule)] = json.loads(egress.rules_file.read_text())["rules"].items()
    assert rule["kind"] == "allowlist" and rule["public_only"] is True
    assert rule["report_key"] == egress.env_id
    assert sorted(rule["entries"]) == sorted(["example.com", "*.example.net", _HOST_NAME])

    for target in ("unlisted.example.org:443", "a.b.example.net:443", "example.com:5432"):
        refused = await egress.bash(sandbox_id, _TUNNEL, target)
        assert refused.stdout == "HTTP/1.1 403 Forbidden", (target, refused)
    # A name on the list that resolves to a private address is refused by the public-only rule.
    if _host_lan_ip() is not None:
        private = await egress.bash(sandbox_id, _TUNNEL, f"{_HOST_NAME}:443")
        assert private.stdout == "HTTP/1.1 403 Forbidden", private
    # An IP literal is never a workspace destination.
    literal = await egress.bash(sandbox_id, _TUNNEL, "93.184.216.34:443")
    assert literal.stdout == "HTTP/1.1 403 Forbidden", literal

    # The proxy writes its report at most every few seconds, only when something changed.
    deadline = time.monotonic() + 40
    hosts: dict = {}
    while time.monotonic() < deadline:
        report = EgressRefusals.model_validate_json(await egress.service.egress_refusals())
        hosts = report.refusals.get(egress.env_id, {})
        if "unlisted.example.org" in hosts and "a.b.example.net" in hosts:
            break
        await asyncio.sleep(1)
    assert hosts["unlisted.example.org"].count == 1
    assert hosts["a.b.example.net"].count == 1
    # Only the refused host names: not the listed one, not a port refusal, not an address.
    assert set(hosts) == {"unlisted.example.org", "a.b.example.net"}, hosts

    online = await egress.bash(sandbox_id, _TUNNEL, "example.com:443")
    if online.stdout != "HTTP/1.1 200 Connection Established":
        pytest.skip(f"offline, or example.com unreachable from here: {online.stdout!r}")


@pytest.mark.asyncio
async def test_a_lost_rules_file_refuses_everything_until_the_sweep_rebuilds_it(egress):
    with _host_echo_server() as (_host_ip, host_port):
        sandbox_id = await egress.create(
            internet_access=True,
            egress={"kind": "allowlist", "entries": [f"{_HOST_NAME}:{host_port}"]},
            service=SERVICE_SANDBOX,
        )
        await _require_listed_reachable(egress, sandbox_id, f"{_HOST_NAME}:{host_port}")
        egress.rules_file.unlink()
        lost = await egress.bash(sandbox_id, _TUNNEL, f"{_HOST_NAME}:{host_port}")
        assert lost.stdout == "HTTP/1.1 503 Service Unavailable", lost
        await egress.service.sweep_networks()  # rebuilt from the network's label
        healed = await egress.bash(sandbox_id, _TUNNEL, f"{_HOST_NAME}:{host_port}")
        assert healed.stdout == "HTTP/1.1 200 Connection Established ECHO:hi", healed
        # Removing the sandbox takes its rule out of the file before its /29 is freed.
        assert await egress.service.remove(sandbox_id) is True
        assert json.loads(egress.rules_file.read_text())["rules"] == {}


_PROXYCHAINS_DOCKERFILE = """\
FROM {base}
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends proxychains4 python3 \
    >/dev/null && rm -rf /var/lib/apt/lists/*
"""

# proxychains4 (an LD_PRELOAD connect shim) through the proxy at an IP
# literal, as the spike did: remote DNS, strict chain. $1 = host, $2 = port.
_PROXYCHAINS_CALL = (
    "hp=${HTTP_PROXY#http://}\n"
    'case "${hp%:*}" in\n'
    '*[!0-9.]*) ip=$(getent hosts ${hp%:*} | cut -d" " -f1);;\n'
    "*) ip=${hp%:*};;\n"
    "esac\n"
    "cat > /tmp/pc.conf <<C\n"
    "strict_chain\nproxy_dns\nremote_dns_subnet 224\ntcp_read_time_out 8000\n"
    "tcp_connect_time_out 8000\n[ProxyList]\nhttp $ip ${hp##*:}\nC\n"
    'proxychains4 -q -f /tmp/pc.conf python3 -c "\n'
    "import socket, sys\n"
    "try:\n"
    "    s = socket.create_connection((sys.argv[1], int(sys.argv[2])), 8)\n"
    "    s.sendall(b'hi\\n'); print(s.recv(100).decode().strip())\n"
    "except OSError as e:\n"
    "    print('FAILED', type(e).__name__)\n"
    '" "$1" "$2" 2>&1 | tail -1\n'
)


@pytest_asyncio.fixture
async def egress_proxychains() -> AsyncIterator[Egress]:
    """The world again, on an image with proxychains4 (built through apt;
    skips when the build cannot run, e.g. offline)."""
    tag = f"collhive-test-pc:{uuid.uuid4().hex[:8]}"
    build = await asyncio.to_thread(
        subprocess.run,
        ["docker", "build", "-q", "-t", tag, "--label", "collhive.test=egress-proxychains", "-"],
        input=_PROXYCHAINS_DOCKERFILE.format(base=DEFAULT_ENVIRONMENT_BASE_IMAGE),
        capture_output=True,
        text=True,
    )
    if build.returncode != 0:
        pytest.skip(f"the proxychains4 test image could not be built: {build.stderr[-200:]}")
    try:
        async for world in _egress_world(tag):
            yield world
    finally:
        subprocess.run(["docker", "rmi", "-f", tag], capture_output=True)


@pytest.mark.asyncio
async def test_proxychains_reaches_a_listed_tcp_service_and_nothing_else(egress_proxychains):
    egress = egress_proxychains
    with _host_echo_server() as (_host_ip, host_port):
        sandbox_id = await egress.create(
            internet_access=True,
            egress={"kind": "allowlist", "entries": [f"{_HOST_NAME}:{host_port}"]},
            service=SERVICE_SANDBOX,
        )
        await _require_listed_reachable(egress, sandbox_id, f"{_HOST_NAME}:{host_port}")
        listed = await egress.bash(sandbox_id, _PROXYCHAINS_CALL, _HOST_NAME, str(host_port))
        assert listed.stdout.strip() == "ECHO:hi", listed
        for host, port in (
            (_HOST_NAME, str(host_port + 1)),
            ("elsewhere.test", str(host_port)),
        ):
            refused = await egress.bash(sandbox_id, _PROXYCHAINS_CALL, host, port)
            assert refused.stdout.strip().startswith("FAILED"), (host, port, refused)
