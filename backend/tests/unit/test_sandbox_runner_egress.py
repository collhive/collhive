"""Per-sandbox networks for internet-enabled sandboxes, over the emulated
daemon (egress).

The real runner app and `SandboxService` (with its `SandboxNetworks`) over
`EmulatedDocker`, which now emulates networks with Docker's own refusals
(duplicate name, overlapping subnet, removing a network with endpoints, a
container on a missing network). Covers: the network a sandbox gets
(internal, no host address, labelled, a /29 from the pool) and the proxy's
connection to it; the create body with and without egress; the network
going with its sandbox on every removal path; orphan cleanup; subnet
allocation (no overlap, reuse, exhaustion); the refusal without a proxy;
and the client's typed errors for both refusals.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import sys
from ipaddress import IPv4Network
from pathlib import Path

import httpx
import httpx2
import pytest
import pytest_asyncio

import backend.sandbox_runner.docker_backend as docker_backend
from backend.constants import SANDBOX_CREATE_GRACE_SECONDS
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.client import (
    SandboxEgressUnavailableClientError,
    SandboxNetworkPoolExhaustedClientError,
    SandboxRunnerClient,
    SandboxRunnerRequestError,
)
from backend.sandbox_runner.config import EgressSettings
from backend.sandbox_runner.docker_backend import (
    ContainerSpec,
    DockerError,
    SandboxEgress,
    build_container_create_body,
)
from backend.sandbox_runner.egress import engine_version
from backend.sandbox_runner.sandboxes import SandboxService, sandbox_image_tag
from backend.sandbox_runner.schemas import CreateSandboxRequest
from backend.tests.fixtures.subprocess_docker import EmulatedDocker, EmulatedHandle

if not sys.platform.startswith("linux"):
    pytest.skip("the emulated daemon's kill-by-marker reads /proc", allow_module_level=True)

TOKEN = "egress-test-token"
ENV_ID = "3f0c6a7e-1b2c-4d5e-8f90-123456789abc"
HASH = "deadbeefcafe0123"
PROXY = "collhive-egress-proxy"
PROXY_URL = "http://egress-proxy:3128"
CREATE = {
    "environment_id": ENV_ID,
    "definition_hash": HASH,
    "session_id": "conv-1",
    "idle_ttl": 900,
    "max_lifetime": 3600,
    "internet_access": True,
}
POOL = IPv4Network("10.213.0.0/16")
# A service's sandbox: it names its egress rule, and an allowlist may carry a port or an address.
SERVICE = {"max_concurrent_calls": 1}


class Clock:
    def __init__(self, now: float = 1_760_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


async def _proxy_endpoint(_key):
    return "10.213.0.2", 3128


class Runner:
    def __init__(self, docker, service, clock, http, proxy):
        self.docker = docker
        self.service = service
        self.clock = clock
        self.http = http
        self.proxy = proxy

    async def create(self, **overrides):
        if "service" in overrides:  # a service's sandbox asks the proxy for its address
            self.service.networks.proxy_endpoint = _proxy_endpoint
        return await self.http.post("/sandboxes", json={**CREATE, **overrides})

    async def created(self, **overrides) -> str:
        response = await self.create(**overrides)
        assert response.status_code == 201, response.text
        return response.json()["sandbox_id"]

    def networks(self):
        return self.docker.networks.live()

    def network_of(self, sandbox_id: str):
        [network] = self.docker.by_id[sandbox_id].docker_networks
        return network


# The rules file of the running test (set by the autouse fixture below).
RULES_FILE = Path("/nonexistent/rules.json")


@pytest.fixture(autouse=True)
def _rules_file(tmp_path, monkeypatch):
    monkeypatch.setitem(globals(), "RULES_FILE", tmp_path / "egress" / "rules.json")


def _settings(pool: IPv4Network = POOL, proxy: str | None = PROXY) -> EgressSettings:
    return EgressSettings(
        proxy_container=proxy, proxy_url=PROXY_URL, pool=pool, rules_file=RULES_FILE
    )


async def _runner(tmp_path, monkeypatch, settings: EgressSettings, *, proxy_labels=None):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    clock = Clock()
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=clock.now)
    proxy = docker.add_named(
        PROXY,
        labels=proxy_labels if proxy_labels is not None else {"collhive.egress_proxy": "true"},
    )
    service = SandboxService(
        EmulatedHandle(docker),
        runtime="runc",
        max_output_bytes=128 * 1024,
        egress=settings,
        clock=clock,
    )
    app = create_runner_app(token=TOKEN, service=service)
    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sandbox-runner",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    return Runner(docker, service, clock, http, proxy)


@pytest_asyncio.fixture
async def runner(tmp_path, monkeypatch):
    r = await _runner(tmp_path, monkeypatch, _settings())
    yield r
    await r.http.aclose()
    await r.docker.close()


# --- the network an internet-enabled sandbox gets -----------------------------------


@pytest.mark.asyncio
async def test_an_internet_enabled_sandbox_gets_its_own_internal_network_with_the_proxy(runner):
    response = await runner.create()
    assert response.status_code == 201, response.text
    info = response.json()
    assert info["internet_access"] is True
    container = runner.docker.by_id[info["sandbox_id"]]

    [network] = runner.networks()
    key = network.config["Labels"]["collhive.sandbox_network"]
    assert network.name == f"collhive-sandbox-{key}" and len(key) == 32
    [subnet] = network.config["IPAM"]["Config"]
    assert network.config == {
        "Name": f"collhive-sandbox-{key}",
        "Driver": "bridge",
        "Internal": True,
        "Attachable": False,
        "EnableIPv6": False,
        "CheckDuplicate": True,
        "IPAM": {"Driver": "default", "Config": [subnet]},
        "Options": {"com.docker.network.bridge.inhibit_ipv4": "true"},
        "Labels": {
            "collhive.managed": "true",
            "collhive.runner_id": "default",
            "collhive.sandbox_network": key,
            "collhive.created_at": str(int(runner.clock.now)),
            "collhive.egress_rule": '{"kind":"public_web"}',
        },
    }
    allocated = ipaddress.ip_network(subnet["Subnet"])
    assert allocated.prefixlen == 29 and allocated.subnet_of(POOL)

    # Exactly two members: the sandbox, and the proxy under its alias.
    assert network.endpoints == {container.id: [], runner.proxy.id: ["egress-proxy"]}
    assert network.connects == [
        {"Container": runner.proxy.id, "EndpointConfig": {"Aliases": ["egress-proxy"]}}
    ]
    # The create body is THE builder's, with this network.
    assert container.config == build_container_create_body(
        ContainerSpec(
            image=f"collhive-env/{ENV_ID}:{HASH}",
            environment_id=ENV_ID,
            session_id="conv-1",
            definition_hash=HASH,
            runtime="runc",
            idle_ttl=900,
            max_lifetime=3600,
            created_at=int(runner.clock.now),
            egress=SandboxEgress(key=key, proxy_url=PROXY_URL),
        )
    )
    assert container.config["HostConfig"]["NetworkMode"] == network.name
    assert runner.service.networks.pending == set()


@pytest.mark.asyncio
async def test_without_internet_access_nothing_changes(runner):
    response = await runner.create(internet_access=False)
    info = response.json()
    container = runner.docker.by_id[info["sandbox_id"]]
    assert info["internet_access"] is False
    assert runner.networks() == [] and runner.docker.network_creates == []
    assert container.config == build_container_create_body(
        ContainerSpec(
            image=f"collhive-env/{ENV_ID}:{HASH}",
            environment_id=ENV_ID,
            session_id="conv-1",
            definition_hash=HASH,
            runtime="runc",
            idle_ttl=900,
            max_lifetime=3600,
            created_at=int(runner.clock.now),
        )
    )
    assert container.config["HostConfig"]["NetworkMode"] == "none"


@pytest.mark.asyncio
async def test_an_absent_flag_means_no_network():
    """An older caller that sends no flag gets today's sandbox."""
    assert CreateSandboxRequest(**{**CREATE, "internet_access": False}) == CreateSandboxRequest(
        **{k: v for k, v in CREATE.items() if k != "internet_access"}
    )


@pytest.mark.asyncio
async def test_two_internet_enabled_sandboxes_never_share_a_network(runner):
    first = await runner.created()
    second = await runner.created(session_id="conv-2")
    a, b = runner.network_of(first), runner.network_of(second)
    assert a is not b
    assert set(a.endpoints) == {first, runner.proxy.id}
    assert set(b.endpoints) == {second, runner.proxy.id}
    subnet_a = ipaddress.ip_network(a.config["IPAM"]["Config"][0]["Subnet"])
    subnet_b = ipaddress.ip_network(b.config["IPAM"]["Config"][0]["Subnet"])
    assert not subnet_a.overlaps(subnet_b)


# --- the network goes with its sandbox, on every path -----------------------------------


def _gone(runner, network) -> None:
    assert network.removed
    assert runner.proxy.docker_networks == [] or network not in runner.proxy.docker_networks
    assert {"Container": runner.proxy.id, "Force": True} in network.disconnects


@pytest.mark.asyncio
async def test_delete_removes_the_network_and_disconnects_the_proxy(runner):
    sandbox_id = await runner.created()
    network = runner.network_of(sandbox_id)
    response = await runner.http.delete(f"/sandboxes/{sandbox_id}")
    assert response.json() == {"removed": True}
    _gone(runner, network)
    assert runner.networks() == []


@pytest.mark.asyncio
async def test_an_expired_sandbox_found_on_use_takes_its_network(runner):
    sandbox_id = await runner.created()
    network = runner.network_of(sandbox_id)
    runner.clock.now += 901
    exec_body = {"argv": ["true"], "timeout": 5}
    response = await runner.http.post(f"/sandboxes/{sandbox_id}/exec", json=exec_body)
    assert response.status_code == 410
    _gone(runner, network)


@pytest.mark.asyncio
async def test_the_lease_sweep_takes_the_network(runner):
    sandbox_id = await runner.created()
    keep = await runner.created(session_id="conv-2")
    network = runner.network_of(sandbox_id)
    runner.clock.now += 600
    await runner.http.post(f"/sandboxes/{keep}/heartbeat")
    runner.clock.now += 400
    assert await runner.service.sweep() == [sandbox_id]
    _gone(runner, network)
    assert [n.name for n in runner.networks()] == [runner.network_of(keep).name]


@pytest.mark.asyncio
@pytest.mark.parametrize("knob", ["reaper_survivors", "reaper_fails"])
async def test_a_sandbox_destroyed_after_a_failed_stop_takes_its_network(runner, knob):
    sandbox_id = await runner.created()
    network = runner.network_of(sandbox_id)
    setattr(runner.docker.by_id[sandbox_id], knob, True)
    body = (
        await runner.http.post(
            f"/sandboxes/{sandbox_id}/exec",
            json={"argv": ["sh", "-c", "sleep 60"], "timeout": 0.5},
        )
    ).json()
    assert body["outcome"] == "sandbox_destroyed"
    _gone(runner, network)


@pytest.mark.asyncio
async def test_a_failed_create_leaves_no_network(runner):
    """The image is missing: nothing is created, the network goes too."""
    response = await runner.create(definition_hash="abcdef12")
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "image_missing"
    assert runner.networks() == []
    assert len(runner.docker.network_creates) == 1  # it was created, then removed
    assert runner.service.networks.pending == set()


@pytest.mark.asyncio
async def test_a_proxy_that_cannot_join_is_a_refusal_and_leaves_no_network(runner):
    runner.docker.fail_connect = True
    response = await runner.create()
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "egress_unavailable"
    assert detail["message"].startswith("Internet access needs the egress proxy: ")
    assert runner.networks() == []
    assert [c for c in runner.docker.by_id.values() if not c.name] == []


@pytest.mark.asyncio
async def test_the_test_runs_teardown_takes_the_network_through_the_client(runner):
    """The orchestrator's test job deletes its sandbox through the client."""
    client = SandboxRunnerClient(
        "http://sandbox-runner",
        TOKEN,
        transport=httpx2.ASGITransport(app=runner.http._transport.app),
    )
    info = await client.create_sandbox(CreateSandboxRequest(**{**CREATE, "session_id": "test-1"}))
    network = runner.network_of(info.sandbox_id)
    assert await client.remove_sandbox(info.sandbox_id) is True
    _gone(runner, network)


# --- orphans --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_sweep_removes_orphaned_networks_and_keeps_live_ones(runner):
    live = await runner.created()
    live_network = runner.network_of(live)
    # An orphan: the runner crashed between the container's removal and the
    # network's (simulated by removing the container behind its back).
    orphan_id = await runner.created(session_id="conv-2")
    orphan = runner.network_of(orphan_id)
    await runner.docker.by_id[orphan_id].delete()
    # Not ours: a network without our label, in the same range.
    foreign = await runner.docker.networks.create(
        {"Name": "someone-else", "IPAM": {"Config": [{"Subnet": "10.213.200.0/29"}]}}
    )
    runner.clock.now += SANDBOX_CREATE_GRACE_SECONDS
    await runner.http.post(f"/sandboxes/{live}/heartbeat")
    removed = await runner.service.sweep_networks()
    assert removed == [orphan.config["Labels"]["collhive.sandbox_network"]]
    _gone(runner, orphan)
    assert not live_network.removed and not foreign.removed


@pytest.mark.asyncio
async def test_startup_reconciliation_removes_orphans(runner):
    """The sweep runs at startup (`sweep_forever`'s first pass): a network a
    previous runner left behind goes then."""
    sandbox_id = await runner.created()
    network = runner.network_of(sandbox_id)
    await runner.docker.by_id[sandbox_id].delete()
    runner.clock.now += SANDBOX_CREATE_GRACE_SECONDS
    task = asyncio.create_task(runner.service.sweep_forever(3600))
    try:
        async with asyncio.timeout(5):
            while not network.removed:
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
    _gone(runner, network)


@pytest.mark.asyncio
async def test_a_young_or_pending_network_is_not_an_orphan(runner):
    sandbox_id = await runner.created()
    network = runner.network_of(sandbox_id)
    await runner.docker.by_id[sandbox_id].delete()
    # Younger than the create grace: kept.
    assert await runner.service.sweep_networks() == []
    assert not network.removed
    # Past the grace but still being set up: kept.
    key = network.config["Labels"]["collhive.sandbox_network"]
    runner.clock.now += SANDBOX_CREATE_GRACE_SECONDS
    runner.service.networks.pending.add(key)
    assert await runner.service.sweep_networks() == []
    runner.service.networks.pending.discard(key)
    assert await runner.service.sweep_networks() == [key]


# --- subnet allocation ------------------------------------------------------------------


def _subnet(network) -> IPv4Network:
    return ipaddress.ip_network(network.config["IPAM"]["Config"][0]["Subnet"])


@pytest.mark.asyncio
async def test_subnets_skip_existing_networks_and_are_reused_after_removal(runner):
    # Something else already holds the first /29 of the pool.
    await runner.docker.networks.create(
        {"Name": "occupant", "IPAM": {"Config": [{"Subnet": "10.213.0.0/29"}]}}
    )
    first = await runner.created()
    second = await runner.created(session_id="conv-2")
    assert _subnet(runner.network_of(first)) == IPv4Network("10.213.0.8/29")
    assert _subnet(runner.network_of(second)) == IPv4Network("10.213.0.16/29")
    await runner.http.delete(f"/sandboxes/{first}")
    third = await runner.created(session_id="conv-3")
    assert _subnet(runner.network_of(third)) == IPv4Network("10.213.0.8/29")


@pytest.mark.asyncio
async def test_concurrent_creates_get_distinct_subnets(runner):
    responses = await asyncio.gather(*(runner.create(session_id=f"c-{i}") for i in range(6)))
    assert [r.status_code for r in responses] == [201] * 6
    subnets = [_subnet(n) for n in runner.networks()]
    assert len(subnets) == 6
    assert all(not a.overlaps(b) for i, a in enumerate(subnets) for b in subnets[i + 1 :]), subnets


@pytest.mark.asyncio
async def test_an_exhausted_pool_is_a_typed_refusal(tmp_path, monkeypatch):
    runner = await _runner(tmp_path, monkeypatch, _settings(pool=IPv4Network("10.213.0.0/28")))
    try:
        await runner.created()
        await runner.created(session_id="conv-2")
        response = await runner.create(session_id="conv-3")
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail["code"] == "network_pool_exhausted"
        assert "ENVIRONMENT_SANDBOX_NETWORK_POOL=10.213.0.0/28" in detail["message"]
        assert len(runner.networks()) == 2
        assert len([c for c in runner.docker.by_id.values() if not c.name]) == 2
        assert runner.service.networks.pending == set()
    finally:
        await runner.http.aclose()
        await runner.docker.close()


# --- no proxy: refused, never an open network ---------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings_proxy", "labels", "running", "reason"),
    [
        (None, None, True, "none is configured on this sandbox runner (set EGRESS_PROXY_CONTAINER"),
        ("missing-proxy", None, True, "its container 'missing-proxy' was not found"),
        (PROXY, {}, True, "is not labelled collhive.egress_proxy=true"),
        (
            PROXY,
            {"collhive.egress_proxy": "yes"},
            True,
            "is not labelled collhive.egress_proxy=true",
        ),
        (PROXY, None, False, "is not running"),
    ],
)
async def test_without_a_usable_proxy_the_start_is_refused(
    tmp_path, monkeypatch, settings_proxy, labels, running, reason
):
    runner = await _runner(
        tmp_path, monkeypatch, _settings(proxy=settings_proxy), proxy_labels=labels
    )
    runner.proxy.started = running
    try:
        response = await runner.create()
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail["code"] == "egress_unavailable"
        assert detail["message"].startswith("Internet access needs the egress proxy: ")
        assert reason in detail["message"]
        # Nothing was created: no network, no sandbox — never an open network.
        assert runner.docker.network_creates == []
        assert [c for c in runner.docker.by_id.values() if not c.name] == []
        # A sandbox without internet access is unaffected.
        assert (await runner.create(internet_access=False)).status_code == 201
    finally:
        await runner.http.aclose()
        await runner.docker.close()


@pytest.mark.asyncio
async def test_the_default_service_has_no_proxy(tmp_path, monkeypatch):
    """`SandboxService` without egress settings (as every caller that
    predates egress builds it) refuses an internet-enabled start."""
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=0)
    docker.add_named(PROXY, labels={"collhive.egress_proxy": "true"})
    service = SandboxService(EmulatedHandle(docker), runtime="runc", max_output_bytes=128 * 1024)
    app = create_runner_app(token=TOKEN, service=service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sandbox-runner",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as http:
        response = await http.post("/sandboxes", json=CREATE)
    await docker.close()
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "egress_unavailable"
    assert docker.network_creates == []


# --- the client's typed errors ------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_client_turns_both_refusals_into_typed_errors(tmp_path, monkeypatch):
    runner = await _runner(
        tmp_path, monkeypatch, _settings(proxy=None, pool=IPv4Network("10.213.0.0/29"))
    )
    client = SandboxRunnerClient(
        "http://sandbox-runner",
        TOKEN,
        transport=httpx2.ASGITransport(app=runner.http._transport.app),
    )
    try:
        with pytest.raises(SandboxEgressUnavailableClientError) as no_proxy:
            await client.create_sandbox(CreateSandboxRequest(**CREATE))
        assert str(no_proxy.value).startswith("Internet access needs the egress proxy: ")
        assert isinstance(no_proxy.value, SandboxRunnerRequestError)
        assert no_proxy.value.status_code == 409

        runner.service.networks.settings = _settings(pool=IPv4Network("10.213.0.0/29"))
        await client.create_sandbox(CreateSandboxRequest(**CREATE))
        with pytest.raises(SandboxNetworkPoolExhaustedClientError) as exhausted:
            await client.create_sandbox(CreateSandboxRequest(**{**CREATE, "session_id": "c-2"}))
        assert "No free /29" in str(exhausted.value)
    finally:
        await runner.http.aclose()
        await runner.docker.close()


# --- Docker Engine minimum -------------------------------------------


@pytest.mark.parametrize(
    ("raw", "parsed"),
    [
        ("26.1.5+dfsg1", (26, 1, 5)),
        ("26.0.0", (26, 0, 0)),
        ("27.3.1", (27, 3, 1)),
        ("25.0.5", (25, 0, 5)),
        ("20.10.24+dfsg1", (20, 10, 24)),
        ("", None),
        ("emulated", None),
        ("v26.0.0", None),
    ],
)
def test_engine_versions_parse(raw, parsed):
    assert engine_version(raw) == parsed


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["25.0.5", "24.0.7", "20.10.24+dfsg1", "", "unknown"])
async def test_an_engine_older_than_26_refuses_internet_access(runner, version):
    runner.docker.engine_version = version
    response = await runner.create()
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "egress_unavailable"
    assert detail["message"].startswith(
        "Internet access needs the egress proxy: Docker Engine 26.0 or newer is required for "
        "internet access (CVE-2024-29018)"
    )
    assert runner.docker.network_creates == []
    assert [c for c in runner.docker.by_id.values() if not c.name] == []
    # Without internet access nothing changes.
    assert (await runner.create(internet_access=False)).status_code == 201


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["26.0.0", "26.1.5+dfsg1", "28.0.1"])
async def test_engine_26_or_newer_is_accepted_and_read_on_every_start(runner, version):
    runner.docker.engine_version = version
    await runner.created()
    await runner.created(session_id="conv-2")
    await runner.created(session_id="conv-3", internet_access=False)  # no network: not read
    assert runner.docker.version_reads == 2


@pytest.mark.asyncio
async def test_a_daemon_downgraded_under_the_runner_is_caught(runner):
    """The version is never cached for the process lifetime."""
    await runner.created()
    runner.docker.engine_version = "25.0.5"
    response = await runner.create(session_id="conv-2")
    assert response.status_code == 409
    assert "Docker Engine 26.0 or newer" in response.json()["detail"]["message"]
    assert "'25.0.5'" in response.json()["detail"]["message"]


# --- a recreated proxy is re-attached ---------------------------------


def _recreate_proxy(runner):
    """What `docker compose up -d` does to the proxy on an upgrade: the old
    container goes (with every network endpoint), a new one, same name and
    label, starts on its own `egress` network only."""
    old = runner.proxy
    old.removed = True
    for network in list(old.docker_networks):
        network.endpoints.pop(old.id, None)
    old.docker_networks.clear()
    runner.proxy = runner.docker.add_named(PROXY, labels={"collhive.egress_proxy": "true"})
    return runner.proxy


@pytest.mark.asyncio
async def test_the_sweep_reattaches_a_recreated_proxy_to_live_sandbox_networks(runner):
    first = await runner.created()
    second = await runner.created(session_id="conv-2")
    networks = [runner.network_of(first), runner.network_of(second)]
    new_proxy = _recreate_proxy(runner)
    assert all(new_proxy.id not in n.endpoints for n in networks)
    assert await runner.service.sweep_networks() == []
    for network in networks:
        assert network.endpoints[new_proxy.id] == ["egress-proxy"]
        assert network.connects[-1] == {
            "Container": new_proxy.id,
            "EndpointConfig": {"Aliases": ["egress-proxy"]},
        }
    # Already attached: the next sweep connects nothing.
    before = [len(n.connects) for n in networks]
    await runner.service.sweep_networks()
    assert [len(n.connects) for n in networks] == before


@pytest.mark.asyncio
async def test_an_orphaned_network_gets_no_proxy_and_no_proxy_means_no_reattach(runner):
    live = await runner.created()
    orphan_id = await runner.created(session_id="conv-2")
    orphan = runner.network_of(orphan_id)
    await runner.docker.by_id[orphan_id].delete()  # inside the create grace: kept
    old_proxy = runner.proxy
    old_proxy.started = False  # the proxy is down: nothing to re-attach
    await runner.service.sweep_networks()
    assert len(runner.network_of(live).connects) == 1 and len(orphan.connects) == 1
    new_proxy = _recreate_proxy(runner)
    await runner.service.sweep_networks()
    assert new_proxy.id in runner.network_of(live).endpoints
    assert new_proxy.id not in orphan.endpoints


@pytest.mark.asyncio
async def test_the_sweep_lists_networks_before_containers(runner, monkeypatch):
    """Listing containers first lets a sandbox created between the
    two listings look like an orphan."""
    order = []
    real_networks, real_containers = runner.docker.networks.list, runner.docker.containers.list

    async def networks_list(**kwargs):
        order.append("networks")
        return await real_networks(**kwargs)

    async def containers_list(**kwargs):
        order.append("containers")
        return await real_containers(**kwargs)

    monkeypatch.setattr(runner.docker.networks, "list", networks_list)
    monkeypatch.setattr(runner.docker.containers, "list", containers_list)
    await runner.service.sweep_networks()
    # (the rules rebuild lists the networks too, first; what matters is that
    # no network listing comes after the containers)
    assert order[-1] == "containers" and set(order[:-1]) == {"networks"}


# --- the network goes when the container was already gone ------------


@pytest.mark.asyncio
async def test_a_container_gone_before_its_delete_still_takes_its_network(runner):
    """`_remove`'s 404 branch: the container vanished between the lookup and
    the delete (removed concurrently) — its network must go anyway."""
    sandbox_id = await runner.created()
    network = runner.network_of(sandbox_id)
    container = runner.docker.by_id[sandbox_id]
    real_delete = container.delete

    async def delete_then_404(**kwargs):
        await real_delete(**kwargs)
        raise DockerError(404, "No such container")

    container.delete = delete_then_404
    assert await runner.service.remove(sandbox_id) is False
    _gone(runner, network)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("internal", "name"),
    [
        (False, "collhive-sandbox-{key}"),  # not internal
        (True, "someone-elses-network"),  # not named for its key
        (True, "collhive-sandbox-0123456789abcdef0123456789abcdef"),  # another key's name
    ],
)
async def test_the_proxy_is_reattached_only_to_networks_shaped_like_ours(runner, internal, name):
    """A network carrying our labels, named by a live
    container's label, still never gets the proxy unless it is internal and
    named collhive-sandbox-<its key>."""
    key = "f" * 32
    network = await runner.docker.networks.create(
        {
            "Name": name.format(key=key),
            "Internal": internal,
            "IPAM": {"Config": [{"Subnet": "10.213.250.0/29"}]},
            "Labels": {"collhive.managed": "true", "collhive.sandbox_network": key},
        }
    )
    runner.docker.add_named(
        "a-container", labels={"collhive.managed": "true", "collhive.sandbox_network": key}
    )
    live = await runner.created()
    _recreate_proxy(runner)
    await runner.service.sweep_networks()
    assert network.connects == [] and network.endpoints == {}
    # A real sandbox network in the same sweep is re-attached.
    assert runner.proxy.id in runner.network_of(live).endpoints


# --- per-sandbox egress rules in the shared rules file ---------


def _file_rules() -> dict:
    """The rules file as the proxy would read it right now: {subnet: rule}."""
    import json

    if not RULES_FILE.exists():
        return {}
    return json.loads(RULES_FILE.read_text())["rules"]


def _file_denied() -> list[str]:
    import json

    return json.loads(RULES_FILE.read_text())["denied_networks"]


def _subnet_of(network) -> str:
    return network.config["IPAM"]["Config"][0]["Subnet"]


@pytest.mark.asyncio
async def test_an_environment_sandbox_gets_the_public_web_rule_explicitly(runner):
    sandbox_id = await runner.created()
    network = runner.network_of(sandbox_id)
    assert _file_rules() == {_subnet_of(network): {"kind": "public_web"}}
    assert network.config["Labels"]["collhive.egress_rule"] == '{"kind":"public_web"}'
    assert (RULES_FILE.stat().st_mode & 0o777) == 0o644
    assert [p.name for p in RULES_FILE.parent.iterdir()] == ["rules.json"]


@pytest.mark.asyncio
async def test_an_allowlist_rule_is_published_and_labelled(runner):
    entries = ["db.corp:5432", "*.example.com", "[fd00::5]:445"]
    response = await runner.create(
        egress={"kind": "allowlist", "entries": entries}, service=SERVICE
    )
    assert response.status_code == 201, response.text
    network = runner.network_of(response.json()["sandbox_id"])
    expected = {"kind": "allowlist", "entries": entries}
    assert _file_rules() == {_subnet_of(network): expected}
    import json

    assert json.loads(network.config["Labels"]["collhive.egress_rule"]) == expected


@pytest.mark.asyncio
async def test_an_environment_allowlist_is_public_only_and_reports_under_the_environment(runner):
    entries = ["*.example.com", "portal.test"]
    response = await runner.create(egress={"kind": "allowlist", "entries": entries})
    assert response.status_code == 201, response.text
    network = runner.network_of(response.json()["sandbox_id"])
    expected = {
        "kind": "allowlist",
        "entries": entries,
        "public_only": True,
        "report_key": ENV_ID,
    }
    assert _file_rules() == {_subnet_of(network): expected}
    import json

    assert json.loads(network.config["Labels"]["collhive.egress_rule"]) == expected
    # What a restart rebuilds from the label is the same rule.
    RULES_FILE.unlink()
    await runner.service.sweep_networks()
    assert _file_rules() == {_subnet_of(network): expected}


@pytest.mark.asyncio
async def test_a_service_allowlist_is_exactly_what_it_asked_for(runner):
    response = await runner.create(
        egress={"kind": "allowlist", "entries": ["portal.test"]}, service=SERVICE
    )
    network = runner.network_of(response.json()["sandbox_id"])
    assert _file_rules() == {_subnet_of(network): {"kind": "allowlist", "entries": ["portal.test"]}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry", ["db.corp:5432", "portal.test:443", "10.0.0.5:445", "[fd00::5]:445", "8.8.8.8:443"]
)
async def test_an_environment_sandbox_refuses_a_port_or_an_ip_entry(runner, entry):
    response = await runner.create(egress={"kind": "allowlist", "entries": ["ok.test", entry]})
    assert response.status_code == 422, response.text
    assert "a workspace reaches public sites only" in response.text
    assert runner.networks() == [] and runner.docker.network_creates == []
    assert _file_rules() == {}


@pytest.mark.asyncio
async def test_without_a_rule_the_create_body_and_the_file_are_what_they_always_were(runner):
    sandbox_id = await runner.created()
    network = runner.network_of(sandbox_id)
    assert network.config["Labels"]["collhive.egress_rule"] == '{"kind":"public_web"}'
    assert RULES_FILE.read_text() == (
        '{"version":1,"denied_networks":'
        + json.dumps(_file_denied(), separators=(",", ":"))
        + ',"rules":{"'
        + _subnet_of(network)
        + '":{"kind":"public_web"}}}'
    )


@pytest.mark.asyncio
async def test_the_refusal_report_is_served_as_the_proxy_wrote_it(runner, tmp_path):
    reports = tmp_path / "reports" / "refusals.json"
    object.__setattr__(runner.service.networks.settings, "reports_file", reports)
    empty = await runner.http.get("/egress/refusals")
    assert empty.status_code == 200 and empty.json() == {"version": 1, "refusals": {}}
    document = {
        "version": 1,
        "refusals": {ENV_ID: {"cdn.test": {"count": 3, "first_seen": 10, "last_seen": 20}}},
    }
    reports.parent.mkdir()
    reports.write_text(json.dumps(document))
    served = await runner.http.get("/egress/refusals")
    assert served.json() == document
    reports.write_text("")  # a file being replaced is never half-read as an error
    assert (await runner.http.get("/egress/refusals")).json() == {"version": 1, "refusals": {}}
    anonymous = httpx.AsyncClient(
        transport=runner.http._transport, base_url="http://sandbox-runner"
    )
    assert (await anonymous.get("/egress/refusals")).status_code in (401, 403)


@pytest.mark.asyncio
async def test_the_client_reads_the_refusal_report(runner, tmp_path):
    reports = tmp_path / "refusals.json"
    object.__setattr__(runner.service.networks.settings, "reports_file", reports)
    reports.write_text(
        json.dumps(
            {
                "version": 1,
                "refusals": {ENV_ID: {"cdn.test": {"count": 3, "first_seen": 10, "last_seen": 20}}},
            }
        )
    )
    client = SandboxRunnerClient(
        "http://sandbox-runner",
        TOKEN,
        transport=httpx2.ASGITransport(app=runner.http._transport.app),
    )
    report = await client.egress_refusals()
    assert report.refusals[ENV_ID]["cdn.test"].count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "egress",
    [
        {"kind": "allowlist", "entries": []},
        {"kind": "allowlist", "entries": ["10.0.0.5"]},
        {"kind": "allowlist", "entries": ["*.example.com:443"]},
        {"kind": "allowlist", "entries": ["a.test", 5]},
        {"kind": "allowlist", "entries": ["a.test"], "extra": 1},
        {"kind": "allowlist"},
        {"kind": "public_web", "entries": ["a.test"]},
        {"kind": "open"},
        {"entries": ["a.test"]},
        "public_web",
    ],
)
async def test_a_bad_rule_is_a_422_and_creates_nothing(runner, egress):
    response = await runner.create(egress=egress)
    assert response.status_code == 422, response.text
    assert runner.networks() == [] and runner.docker.network_creates == []
    assert _file_rules() == {}


@pytest.mark.asyncio
async def test_a_rule_needs_internet_access(runner):
    response = await runner.create(internet_access=False, egress={"kind": "public_web"})
    assert response.status_code == 422
    assert runner.networks() == []


@pytest.mark.asyncio
async def test_the_rule_is_in_the_file_before_the_container_joins_the_network(runner):
    seen = []
    real_create = runner.docker.containers.create

    async def create(*, config):
        seen.append(_file_rules())  # what the proxy would see when the container is created
        return await real_create(config=config)

    runner.docker.containers.create = create
    sandbox_id = await runner.created(
        egress={"kind": "allowlist", "entries": ["db.corp:5432"]}, service=SERVICE
    )
    subnet = _subnet_of(runner.network_of(sandbox_id))
    assert seen == [{subnet: {"kind": "allowlist", "entries": ["db.corp:5432"]}}]


@pytest.mark.asyncio
async def test_the_rule_leaves_the_file_after_the_container_and_before_the_network(runner):
    sandbox_id = await runner.created()
    network = runner.network_of(sandbox_id)
    subnet = _subnet_of(network)
    container = runner.docker.by_id[sandbox_id]
    events = []
    real_delete, real_container_delete = network.delete, container.delete

    async def delete_container(**kwargs):
        events.append(("container_removed", subnet in _file_rules()))
        return await real_container_delete(**kwargs)

    async def delete_network():
        events.append(("network_removed", subnet in _file_rules(), container.removed))
        return await real_delete()

    container.delete = delete_container
    network.delete = delete_network
    assert (await runner.http.delete(f"/sandboxes/{sandbox_id}")).json() == {"removed": True}
    # The rule was still in force while the container went; gone when the
    # network (and so its /29) was removed.
    assert events == [("container_removed", True), ("network_removed", False, True)]
    assert _file_rules() == {}


@pytest.mark.asyncio
async def test_a_rule_that_cannot_be_removed_keeps_the_network(runner, monkeypatch):
    """The /29 is not freed while its rule is still in the file: the sweep
    retries once the file is writable again."""
    sandbox_id = await runner.created()
    network = runner.network_of(sandbox_id)
    subnet = _subnet_of(network)
    runner.docker.by_id[sandbox_id].removed = True  # the container is already gone
    import backend.sandbox_runner.egress as egress_module

    def broken(*_args):
        raise OSError("read-only file system")

    monkeypatch.setattr(egress_module, "write_rules_file", broken)
    key = network.config["Labels"]["collhive.sandbox_network"]
    assert await runner.service.networks.close(key) is False
    assert not network.removed and subnet in _file_rules()
    monkeypatch.undo()
    assert await runner.service.networks.close(key) is True
    assert network.removed and _file_rules() == {}


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_written_refuses_the_start_and_leaves_nothing(
    runner, monkeypatch
):
    import backend.sandbox_runner.egress as egress_module

    def broken(*_args):
        raise OSError("read-only file system")

    monkeypatch.setattr(egress_module, "write_rules_file", broken)
    response = await runner.create()
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "egress_unavailable"
    assert "rules file" in response.json()["detail"]["message"]
    assert (
        runner.networks() == []
        and [c for c in runner.docker.by_id.values() if c is not runner.proxy] == []
    )


@pytest.mark.asyncio
async def test_denied_networks_are_the_pool_and_every_docker_network(runner):
    host_net = await runner.docker.networks.create(
        {
            "Name": "collhive_default",
            "IPAM": {"Config": [{"Subnet": "172.19.0.0/16"}, {"Subnet": "fd12:3456::/64"}]},
        }
    )
    other = await runner.docker.networks.create(
        {"Name": "collhive_egress", "IPAM": {"Config": [{"Subnet": "172.31.255.128/26"}]}}
    )
    await runner.created()
    await runner.created(session_id="conv-2")
    denied = _file_denied()
    sandbox_subnets = set(_file_rules())
    assert len(sandbox_subnets) == 2
    assert set(denied) == {
        "10.213.0.0/16",
        "172.19.0.0/16",
        "fd12:3456::/64",
        "172.31.255.128/26",
        *sandbox_subnets,
    }
    # A network created later is picked up by the next sweep.
    await runner.docker.networks.create(
        {"Name": "later", "IPAM": {"Config": [{"Subnet": "192.168.77.0/24"}]}}
    )
    await runner.service.sweep_networks()
    assert "192.168.77.0/24" in _file_denied()
    assert host_net and other


@pytest.mark.asyncio
async def test_the_sweep_rebuilds_the_file_from_the_network_labels(runner):
    first = await runner.created(
        egress={"kind": "allowlist", "entries": ["db.corp:5432"]}, service=SERVICE
    )
    second = await runner.created(session_id="conv-2")
    expected = _file_rules()
    assert len(expected) == 2
    RULES_FILE.unlink()  # a lost file ...
    await runner.service.sweep_networks()
    assert _file_rules() == expected  # ... heals on the next sweep

    # A runner restart: a brand-new service over the same daemon, no memory.
    from backend.sandbox_runner.sandboxes import SandboxService
    from backend.tests.fixtures.subprocess_docker import EmulatedHandle

    restarted = SandboxService(
        EmulatedHandle(runner.docker),
        runtime="runc",
        max_output_bytes=128 * 1024,
        egress=_settings(),
        clock=runner.clock,
    )
    RULES_FILE.write_text("garbage")
    await restarted.sweep_networks()
    assert _file_rules() == expected
    # It also carries on from there: a removal through the new instance works.
    removed_key = runner.network_of(first).config["Labels"]["collhive.sandbox_network"]
    runner.docker.by_id[first].removed = True
    assert await restarted.networks.close(removed_key) is True
    assert list(_file_rules()) == [_subnet_of(runner.network_of(second))]


@pytest.mark.asyncio
async def test_the_rebuild_defaults_an_unlabelled_network_to_public_web_and_fails_closed_on_junk(
    runner,
):
    """A network a legacy runner made has no rule label (and keeps working as
    public_web); a label nobody can read gets no rule at all."""
    legacy = await runner.created()
    junk = await runner.created(session_id="conv-2")
    legacy_net, junk_net = runner.network_of(legacy), runner.network_of(junk)
    del legacy_net.config["Labels"]["collhive.egress_rule"]
    junk_net.config["Labels"]["collhive.egress_rule"] = (
        '{"kind":"allowlist","entries":["10.0.0.1"]}'
    )
    await runner.service.sweep_networks()
    assert _file_rules() == {_subnet_of(legacy_net): {"kind": "public_web"}}


@pytest.mark.asyncio
async def test_the_rebuild_ignores_networks_that_are_not_shaped_like_ours(runner):
    await runner.docker.networks.create(
        {
            "Name": "someone-elses-network",
            "IPAM": {"Config": [{"Subnet": "10.213.9.0/29"}]},
            "Labels": {
                "collhive.managed": "true",
                "collhive.sandbox_network": "0123456789abcdef0123456789abcdef",
                "collhive.egress_rule": '{"kind":"public_web"}',
            },
        }
    )
    await runner.service.sweep_networks()
    assert _file_rules() == {}


@pytest.mark.asyncio
async def test_a_sweep_never_puts_back_the_rule_of_a_network_being_removed(runner):
    sandbox_id = await runner.created()
    network = runner.network_of(sandbox_id)
    key = network.config["Labels"]["collhive.sandbox_network"]
    runner.docker.by_id[sandbox_id].removed = True
    runner.service.networks._closing.add(key)
    await runner.service.sweep_networks()
    assert _file_rules() == {}


@pytest.mark.asyncio
async def test_without_a_proxy_nothing_is_written(tmp_path, monkeypatch):
    r = await _runner(tmp_path, monkeypatch, _settings(proxy=None))
    try:
        await r.service.sweep_networks()
        assert not RULES_FILE.exists()
    finally:
        await r.http.aclose()
        await r.docker.close()


async def _restarted(runner):
    """A brand-new service over the same daemon: no memory, as after a restart."""
    from backend.sandbox_runner.sandboxes import SandboxService
    from backend.tests.fixtures.subprocess_docker import EmulatedHandle

    return SandboxService(
        EmulatedHandle(runner.docker),
        runtime="runc",
        max_output_bytes=128 * 1024,
        egress=_settings(),
        clock=runner.clock,
    )


@pytest.mark.asyncio
async def test_a_create_before_the_first_sweep_keeps_the_live_sandboxes_rules(runner):
    live = await runner.created(
        egress={"kind": "allowlist", "entries": ["db.corp:5432"]}, service=SERVICE
    )
    live_subnet = _subnet_of(runner.network_of(live))
    before = _file_rules()
    restarted = await _restarted(runner)  # `_rules` is empty; no sweep has run
    await restarted.networks.open()
    after = _file_rules()
    assert after[live_subnet] == before[live_subnet]
    assert len(after) == 2


@pytest.mark.asyncio
async def test_a_removal_before_the_first_sweep_keeps_the_other_rules(runner):
    kept = await runner.created()
    gone = await runner.created(session_id="conv-2")
    kept_subnet = _subnet_of(runner.network_of(kept))
    key = runner.network_of(gone).config["Labels"]["collhive.sandbox_network"]
    runner.docker.by_id[gone].removed = True
    restarted = await _restarted(runner)
    assert await restarted.networks.close(key) is True
    assert list(_file_rules()) == [kept_subnet]


@pytest.mark.asyncio
async def test_the_app_rebuilds_the_rules_file_before_it_serves(runner):
    await runner.created()
    expected = _file_rules()
    RULES_FILE.unlink()
    restarted = await _restarted(runner)
    app = create_runner_app(token=TOKEN, service=restarted)
    async with app.router.lifespan_context(app):
        assert _file_rules() == expected


@pytest.mark.asyncio
async def test_denied_networks_include_a_live_sandbox_network_outside_the_pool(runner):
    """An operator's pool change must not leave old /29s reachable."""
    await runner.docker.networks.create(
        {
            "Name": "collhive-sandbox-" + "ab" * 16,
            "Internal": True,
            "IPAM": {"Config": [{"Subnet": "192.168.99.8/29"}]},
            "Labels": {
                "collhive.managed": "true",
                "collhive.sandbox_network": "ab" * 16,
                "collhive.egress_rule": '{"kind":"public_web"}',
            },
        }
    )
    await runner.service.sweep_networks()
    assert "192.168.99.8/29" in _file_denied()


@pytest.mark.asyncio
async def test_a_docker_error_while_publishing_is_egress_unavailable_and_leaves_no_network(
    runner, monkeypatch
):
    real = runner.docker.networks.list
    calls = []

    async def failing(**kwargs):
        calls.append(kwargs)
        if len(calls) >= 2:  # the listing inside the publish
            raise DockerError(500, "daemon went away")
        return await real(**kwargs)

    monkeypatch.setattr(runner.docker.networks, "list", failing)
    response = await runner.create()
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "egress_unavailable"
    monkeypatch.undo()
    assert runner.networks() == []


@pytest.mark.asyncio
async def test_a_network_already_gone_takes_its_rule_out_of_the_file(runner):
    sandbox_id = await runner.created()
    network = runner.network_of(sandbox_id)
    key = network.config["Labels"]["collhive.sandbox_network"]
    assert _file_rules()
    network.removed = True  # gone behind the runner's back: show() answers 404
    assert await runner.service.networks.close(key) is False
    assert _file_rules() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("proxy_env", [True, False])
async def test_a_networked_service_sandbox_records_the_proxy_env_flag_and_starts_daemons_with_it(
    runner, monkeypatch, proxy_env
):
    from backend.constants import ENVIRONMENT_LABEL_SERVICE_PROXY_ENV

    async def endpoint(_key):
        return "10.213.0.2", 3128

    started: list[dict] = []
    monkeypatch.setattr(runner.service.networks, "proxy_endpoint", endpoint)
    monkeypatch.setattr(
        runner.service.daemons, "start", lambda *args, **kwargs: started.append(kwargs)
    )
    service = {
        "max_concurrent_calls": 1,
        "daemons": [{"name": "web", "command": ["/bin/true"]}],
        **({"proxy_env": True} if proxy_env else {}),
    }
    sandbox_id = await runner.created(egress={"kind": "public_web"}, service=service)
    labels = runner.docker.by_id[sandbox_id].config["Labels"]
    assert (labels.get(ENVIRONMENT_LABEL_SERVICE_PROXY_ENV) == "1") is proxy_env
    assert [kw["proxy_env"] for kw in started] == [proxy_env]
    assert [kw["proxychains"] for kw in started] == [True]


@pytest.mark.asyncio
async def test_a_service_sandbox_without_network_access_never_gets_the_proxy_env(
    runner, monkeypatch
):
    from backend.constants import ENVIRONMENT_LABEL_SERVICE_PROXY_ENV

    sandbox_id = await runner.created(
        internet_access=False, service={"max_concurrent_calls": 1, "proxy_env": True}
    )
    labels = runner.docker.by_id[sandbox_id].config["Labels"]
    assert ENVIRONMENT_LABEL_SERVICE_PROXY_ENV not in labels
