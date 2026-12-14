"""GPU sandboxes on the runner: the setting, the boot check, the request bodies, the
allocation and its release, and the wire.

No GPU here: the probe containers are a scripted fake (`FakeProbe`), the sandboxes run over the
emulated Docker, and the Docker request bodies are asserted field by field. What a real GPU does
inside a sandbox is not tested here (see ARCHITECTURE.md, GPU sandboxes).
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import sys

import httpx
import httpx2
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError
from pydantic import ValidationError

import backend.sandbox_runner.docker_backend as docker_backend
from backend.constants import GpuVendor
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.client import (
    SandboxGpuBusyClientError,
    SandboxGpuUnavailableClientError,
    SandboxRunnerClient,
    SandboxRunnerPredatesGpuClientError,
    SandboxRunnerRequestError,
    _create_body,
)
from backend.sandbox_runner.config import (
    GpuEntry,
    GpuSetting,
    SandboxRunnerConfigError,
    parse_gpu_setting,
)
from backend.sandbox_runner.docker_backend import ContainerSpec, build_container_create_body
from backend.sandbox_runner.gpus import (
    GpuCheckError,
    GpuDevice,
    ProbeFailedError,
    ProbeResult,
    amd_open_body,
    amd_read_body,
    check_gpus,
    gpu_host_config,
    nvidia_probe_body,
)
from backend.sandbox_runner.sandboxes import SandboxService, sandbox_image_tag
from backend.sandbox_runner.schemas import CreateSandboxRequest
from backend.tests.fixtures.subprocess_docker import EmulatedDocker, EmulatedHandle

if not sys.platform.startswith("linux"):
    pytest.skip("the emulated daemon's kill-by-marker reads /proc", allow_module_level=True)

TOKEN = "gpu-test-token"
ENV_ID = "3f0c6a7e-1b2c-4d5e-8f90-123456789abc"
HASH = "deadbeefcafe0123"
CREATE = {
    "environment_id": ENV_ID,
    "definition_hash": HASH,
    "session_id": "conv-1",
    "idle_ttl": 900,
    "max_lifetime": 3600,
}
UUID_A = "GPU-3f0c6a7e-1b2c-4d5e-8f90-123456789abc"
UUID_B = "GPU-aaaaaaaa-1b2c-4d5e-8f90-123456789abc"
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
NVIDIA_GPU = GpuDevice("nvidia:0", GpuVendor.NVIDIA, "0", "NVIDIA L4", 24576)
AMD_GPU = GpuDevice(
    "amd:renderD129", GpuVendor.AMD, "renderD129", "AMD Instinct", 65520, ("44", "109")
)


# --- SANDBOX_RUNNER_GPUS ----------------------------------------------------------------------


@pytest.mark.parametrize("raw", [None, "", "  ", "none", "NONE"])
def test_unset_or_none_offers_no_gpu(raw):
    setting = parse_gpu_setting(raw)
    assert setting == GpuSetting() and not setting.enabled


def test_all_discovers():
    setting = parse_gpu_setting(" all ")
    assert setting.discover_all and setting.enabled and setting.entries == ()


def test_a_list_names_nvidia_by_index_or_uuid_and_amd_by_render_node():
    setting = parse_gpu_setting(f"nvidia:0, nvidia:{UUID_A},amd:renderD129")
    assert setting.entries == (
        GpuEntry(GpuVendor.NVIDIA, "0"),
        GpuEntry(GpuVendor.NVIDIA, UUID_A),
        GpuEntry(GpuVendor.AMD, "renderD129"),
    )
    assert [e.token for e in setting.entries][0] == "nvidia:0"


@pytest.mark.parametrize(
    ("raw", "fragment"),
    [
        ("intel:0", "not a valid INTEL GPU"),
        ("nvidia", "not a valid NVIDIA GPU"),
        ("nvidia:", "not a valid NVIDIA GPU"),
        ("nvidia:GPU-xyz", "not a valid NVIDIA GPU"),
        ("nvidia:MIG-abc", "not a valid NVIDIA GPU"),
        ("amd:0", "not a valid AMD GPU"),
        ("amd:/dev/dri/renderD129", "not a valid AMD GPU"),
        ("nvidia:0,,amd:renderD129", "the vendor must be nvidia, amd or intel"),
        ("nvidia:0,", "the vendor must be nvidia, amd or intel"),
        ("nvidia:0,nvidia:0", "lists nvidia:0 twice"),
        ("nvidia:00", "not a valid NVIDIA GPU"),
        ("nvidia:01", "not a valid NVIDIA GPU"),
        ("none,nvidia:0", "the vendor must be nvidia, amd or intel"),
        ("all,nvidia:0", "the vendor must be nvidia, amd or intel"),
        (",".join(f"nvidia:{n}" for n in range(33)), "at most 32"),
    ],
)
def test_a_bad_entry_refuses_naming_it(raw, fragment):
    with pytest.raises(SandboxRunnerConfigError, match="SANDBOX_RUNNER_GPUS") as raised:
        parse_gpu_setting(raw)
    assert fragment in str(raised.value)


# --- the Docker request bodies ----------------------------------------------------------------


def _gpu_body(gpu, **spec_fields):
    return build_container_create_body(dataclasses.replace(SPEC, gpu=gpu, **spec_fields))


def test_no_gpu_builds_todays_body():
    body = build_container_create_body(SPEC)
    host = body["HostConfig"]
    assert not {"DeviceRequests", "Devices", "GroupAdd"} & host.keys()
    assert "collhive.gpu" not in body["Labels"]


def test_an_nvidia_sandbox_is_given_that_device_through_a_device_request():
    body = _gpu_body(NVIDIA_GPU)
    host = body["HostConfig"]
    assert host["DeviceRequests"] == [
        {
            "Driver": "nvidia",
            "DeviceIDs": ["0"],
            "Capabilities": [["gpu", "compute", "utility", "graphics"]],
        }
    ]
    assert "Devices" not in host and "GroupAdd" not in host
    assert body["Labels"]["collhive.gpu"] == "nvidia:0"


def test_an_nvidia_device_is_named_by_uuid_when_the_runner_found_it_that_way():
    gpu = GpuDevice(f"nvidia:{UUID_A}", GpuVendor.NVIDIA, UUID_A, "NVIDIA L4", 24576)
    request = _gpu_body(gpu)["HostConfig"]["DeviceRequests"][0]
    assert request["DeviceIDs"] == [UUID_A] and "Count" not in request


def test_an_amd_sandbox_gets_kfd_and_its_own_render_node_only_and_the_groups():
    body = _gpu_body(AMD_GPU)
    host = body["HostConfig"]
    assert host["Devices"] == [
        {"PathOnHost": "/dev/kfd", "PathInContainer": "/dev/kfd", "CgroupPermissions": "rwm"},
        {
            "PathOnHost": "/dev/dri/renderD129",
            "PathInContainer": "/dev/dri/renderD129",
            "CgroupPermissions": "rwm",
        },
    ]
    assert host["GroupAdd"] == ["44", "109"]
    assert "DeviceRequests" not in host
    assert body["Labels"]["collhive.gpu"] == "amd:renderD129"
    # Never the whole /dev/dri, another card's node or a card node.
    paths = [d["PathOnHost"] for d in host["Devices"]]
    assert "/dev/dri" not in paths and not any("card" in p for p in paths)


@pytest.mark.parametrize("gpu", [NVIDIA_GPU, AMD_GPU])
def test_a_gpu_changes_nothing_of_the_hardening(gpu):
    plain = build_container_create_body(SPEC)
    body = _gpu_body(gpu)
    added = {"DeviceRequests", "Devices", "GroupAdd"}
    host = {k: v for k, v in body["HostConfig"].items() if k not in added}
    assert host == plain["HostConfig"]
    assert body["HostConfig"]["CapDrop"] == ["ALL"]
    assert body["HostConfig"]["SecurityOpt"] == ["no-new-privileges"]
    assert body["HostConfig"]["ReadonlyRootfs"] is True
    assert body["HostConfig"]["NetworkMode"] == "none"
    assert "Privileged" not in body["HostConfig"] and "Binds" not in body["HostConfig"]
    assert body["User"] == plain["User"]
    assert {k: v for k, v in body.items() if k not in ("HostConfig", "Labels")} == {
        k: v for k, v in plain.items() if k not in ("HostConfig", "Labels")
    }
    labels = {k: v for k, v in body["Labels"].items() if k != "collhive.gpu"}
    assert labels == plain["Labels"]


def test_gpu_host_config_is_what_the_body_uses():
    assert gpu_host_config(AMD_GPU).items() <= _gpu_body(AMD_GPU)["HostConfig"].items()
    assert gpu_host_config(NVIDIA_GPU).items() <= _gpu_body(NVIDIA_GPU)["HostConfig"].items()


def test_an_amd_gpu_without_groups_adds_none():
    gpu = dataclasses.replace(AMD_GPU, groups=())
    assert "GroupAdd" not in _gpu_body(gpu)["HostConfig"]


def test_gvisor_is_refused_with_a_gpu():
    with pytest.raises(ValueError, match="runc only"):
        _gpu_body(NVIDIA_GPU, runtime="runsc")
    assert build_container_create_body(dataclasses.replace(SPEC, runtime="runsc"))


def test_a_service_sandbox_gets_no_gpu():
    with pytest.raises(ValueError, match="no GPU"):
        _gpu_body(NVIDIA_GPU, service_max_concurrent_calls=2)


# --- the boot check ---------------------------------------------------------------------------


class FakeProbe:
    """A scripted probe runner: *routes* are tried in order against the create body."""

    def __init__(self):
        self.bodies: list[dict] = []
        self.routes: list = []

    def when(self, predicate, result):
        self.routes.append((predicate, result))
        return self

    async def __call__(self, body):
        self.bodies.append(copy.deepcopy(body))
        for predicate, result in self.routes:
            if predicate(body):
                if isinstance(result, Exception):
                    raise result
                return result
        raise ProbeFailedError("no such probe scripted")


def _is_nvidia(*ids):
    def match(body):
        requests = body["HostConfig"].get("DeviceRequests")
        return bool(requests) and requests[0].get("DeviceIDs") == list(ids)

    return match


def _is_nvidia_all(body):
    requests = body["HostConfig"].get("DeviceRequests")
    return bool(requests) and requests[0].get("Count") == -1


def _is_amd_read(node):
    return lambda body: (
        body["Cmd"][-1] == node
        and "Mounts" in body["HostConfig"]
        and "GroupAdd" not in body["HostConfig"]
    )


def _is_amd_open(node):
    return lambda body: body["Cmd"][-1] == node and "GroupAdd" in body["HostConfig"]


def _is_amd_list(body):
    return body["Cmd"][-1] == _list_script()


def _list_script():
    from backend.sandbox_runner.gpus import _AMD_LIST_SCRIPT

    return _AMD_LIST_SCRIPT


def _amd_read_output(
    *,
    vendor="0x1002",
    kfd="993",
    node_gid="993",
    named="993,44,",
    vram=68719476736,
    pci="0000:03:00.0",
):
    return ProbeResult(
        0,
        f"kfd_gid={kfd}\nnode_gid={node_gid}\nvendor={vendor}\nvram={vram}\n"
        f"product=AMD Instinct MI210\ndevice=0x740f\npci={pci}\nnamed_gids={named}\n",
    )


def _check(setting, probe):
    return asyncio.run(check_gpus(setting, probe))


def test_none_runs_no_probe():
    probe = FakeProbe()
    assert _check(GpuSetting(), probe) == []
    assert probe.bodies == []


def test_an_nvidia_entry_passes_when_nvidia_smi_lists_it():
    probe = FakeProbe().when(_is_nvidia("0"), ProbeResult(0, f"0, {UUID_A}, NVIDIA L4, 23034\n"))
    (gpu,) = _check(parse_gpu_setting("nvidia:0"), probe)
    # The canonical id is the UUID, whatever the setting said; the index stays for display.
    assert gpu == GpuDevice(
        f"nvidia:{UUID_A}",
        GpuVendor.NVIDIA,
        UUID_A,
        "NVIDIA L4",
        23034,
        index="0",
        aliases=("nvidia:0",),
    )
    body = probe.bodies[0]
    assert body["Entrypoint"] == ["nvidia-smi"]
    assert body["HostConfig"]["DeviceRequests"][0]["Capabilities"] == [
        ["gpu", "compute", "utility", "graphics"]
    ]
    assert body["HostConfig"]["CapDrop"] == ["ALL"] and body["HostConfig"]["NetworkMode"] == "none"
    assert body["User"] == "65534:65534" and body["HostConfig"]["ReadonlyRootfs"] is True


def test_an_nvidia_probe_that_fails_refuses_naming_the_gpu_and_the_cause():
    probe = FakeProbe().when(_is_nvidia("7"), ProbeResult(9, "Failed to initialize NVML"))
    with pytest.raises(GpuCheckError) as raised:
        _check(
            parse_gpu_setting("nvidia:0,nvidia:7"),
            probe.when(_is_nvidia("0"), ProbeResult(0, f"0, {UUID_A}, L4, 1\n")),
        )
    message = str(raised.value)
    assert "nvidia:7 failed its check" in message
    assert "Failed to initialize NVML" in message and "Container Toolkit" in message


def test_docker_refusing_the_nvidia_driver_refuses_boot():
    probe = FakeProbe().when(
        lambda b: True,
        ProbeFailedError('Docker refused the probe: could not select device driver "nvidia"'),
    )
    with pytest.raises(GpuCheckError, match="Container Toolkit"):
        _check(parse_gpu_setting("nvidia:0"), probe)


def test_nvidia_smi_listing_other_than_one_gpu_for_one_device_refuses():
    two = f"0, {UUID_A}, L4, 1\n1, {UUID_B}, L4, 1\n"
    with pytest.raises(GpuCheckError, match="listed 2 GPUs"):
        _check(
            parse_gpu_setting("nvidia:0"), FakeProbe().when(_is_nvidia("0"), ProbeResult(0, two))
        )
    with pytest.raises(GpuCheckError, match="listed 0 GPUs"):
        _check(parse_gpu_setting("nvidia:0"), FakeProbe().when(_is_nvidia("0"), ProbeResult(0, "")))


def _amd_probe(node="renderD129", **read):
    return (
        FakeProbe()
        .when(_is_amd_read(node), _amd_read_output(**read))
        .when(_is_amd_open(node), ProbeResult(0, "opened\n"))
    )


def test_an_amd_entry_is_read_then_opened_exactly_as_a_sandbox_would():
    probe = _amd_probe()
    (gpu,) = _check(parse_gpu_setting("amd:renderD129"), probe)
    assert gpu.id == "amd:renderD129" and gpu.vendor is GpuVendor.AMD
    assert gpu.model == "AMD Instinct MI210" and gpu.memory_mib == 65536
    # The node's owning groups and the host's render and video ids, once each, never root's.
    assert gpu.groups == ("44", "993")
    read, opened = probe.bodies
    # The read probe never opens the nodes; it has the devices and the host's group file.
    assert "exec 3<>" not in read["Cmd"][2]
    assert read["HostConfig"]["Mounts"] == [
        {"Type": "bind", "Source": "/etc/group", "Target": "/host-group", "ReadOnly": True}
    ]
    assert [d["PathOnHost"] for d in read["HostConfig"]["Devices"]] == [
        "/dev/kfd",
        "/dev/dri/renderD129",
    ]
    # The open probe IS the sandbox's own device and group configuration.
    assert gpu_host_config(gpu).items() <= opened["HostConfig"].items()
    assert opened["User"] == "65534:65534"
    assert "Mounts" not in opened["HostConfig"]


def test_group_zero_is_never_added():
    probe = _amd_probe(kfd="0", node_gid="0", named="0,44,")
    (gpu,) = _check(parse_gpu_setting("amd:renderD129"), probe)
    assert gpu.groups == ("44",)


def test_an_amd_node_that_cannot_be_read_or_opened_refuses():
    read_fails = FakeProbe().when(_is_amd_read("renderD129"), ProbeResult(1, "stat: cannot stat"))
    with pytest.raises(GpuCheckError, match="amd:renderD129 failed its check.*could not be read"):
        _check(parse_gpu_setting("amd:renderD129"), read_fails)
    no_open = (
        FakeProbe()
        .when(_is_amd_read("renderD129"), _amd_read_output())
        .when(_is_amd_open("renderD129"), ProbeResult(2, "Permission denied"))
    )
    with pytest.raises(GpuCheckError, match="could not open /dev/kfd and /dev/dri/renderD129"):
        _check(parse_gpu_setting("amd:renderD129"), no_open)
    # "exit 0 without the word" is not an open either.
    silent = (
        FakeProbe()
        .when(_is_amd_read("renderD129"), _amd_read_output())
        .when(_is_amd_open("renderD129"), ProbeResult(0, ""))
    )
    with pytest.raises(GpuCheckError, match="could not open"):
        _check(parse_gpu_setting("amd:renderD129"), silent)


def test_a_listed_node_that_is_not_an_amd_gpu_refuses():
    with pytest.raises(GpuCheckError, match="is not an AMD GPU"):
        _check(parse_gpu_setting("amd:renderD129"), _amd_probe(vendor="0x8086"))


def test_a_mixed_list_checks_every_gpu_and_keeps_the_order():
    probe = _amd_probe().when(_is_nvidia("0"), ProbeResult(0, f"0, {UUID_A}, NVIDIA L4, 23034\n"))
    gpus = _check(parse_gpu_setting("amd:renderD129,nvidia:0"), probe)
    assert [g.id for g in gpus] == ["amd:renderD129", f"nvidia:{UUID_A}"]


def test_all_finds_every_nvidia_gpu_by_uuid_and_every_amd_gpu_and_skips_a_foreign_render_node():
    probe = (
        FakeProbe()
        .when(
            _is_nvidia_all,
            ProbeResult(0, f"0, {UUID_A}, NVIDIA L4, 23034\n1, {UUID_B}, NVIDIA L4, 23034\n"),
        )
        .when(_is_amd_list, ProbeResult(0, "renderD128\nrenderD129\nKFD\n"))
        .when(_is_amd_read("renderD128"), _amd_read_output(vendor="0x8086"))
        .when(_is_amd_read("renderD129"), _amd_read_output())
        .when(_is_amd_open("renderD129"), ProbeResult(0, "opened\n"))
    )
    gpus = _check(parse_gpu_setting("all"), probe)
    assert [g.id for g in gpus] == [f"nvidia:{UUID_A}", f"nvidia:{UUID_B}", "amd:renderD129"]
    assert gpus[0].ref == UUID_A
    # The listing probe mounts /dev read-only and opens nothing.
    listing = next(b for b in probe.bodies if b["Cmd"][-1] == _list_script())
    assert listing["HostConfig"]["Mounts"] == [
        {"Type": "bind", "Source": "/dev", "Target": "/host-dev", "ReadOnly": True}
    ]
    assert listing["HostConfig"]["NetworkMode"] == "none"


def test_all_finding_none_refuses():
    probe = (
        FakeProbe()
        .when(_is_nvidia_all, ProbeFailedError('could not select device driver "nvidia"'))
        .when(_is_amd_list, ProbeResult(0, "renderD128\n"))
    )
    with pytest.raises(GpuCheckError, match="=all found no GPU"):
        _check(parse_gpu_setting("all"), probe)
    # Docker unable to run any probe finds none either.
    with pytest.raises(GpuCheckError, match="=all found no GPU"):
        _check(parse_gpu_setting("all"), FakeProbe())


def test_all_with_a_discovered_amd_gpu_that_fails_its_open_refuses():
    probe = (
        FakeProbe()
        .when(_is_nvidia_all, ProbeResult(1, ""))
        .when(_is_amd_list, ProbeResult(0, "renderD129\nKFD\n"))
        .when(_is_amd_read("renderD129"), _amd_read_output())
        .when(_is_amd_open("renderD129"), ProbeResult(1, "denied"))
    )
    with pytest.raises(GpuCheckError, match="amd:renderD129 failed its check"):
        _check(parse_gpu_setting("all"), probe)


def test_the_probe_bodies_are_hardened():
    for body in (nvidia_probe_body(["0"]), amd_read_body("renderD129"), amd_open_body(AMD_GPU)):
        host = body["HostConfig"]
        assert host["CapDrop"] == ["ALL"] and host["NetworkMode"] == "none"
        assert host["SecurityOpt"] == ["no-new-privileges"] and host["ReadonlyRootfs"] is True
        assert "Privileged" not in host and body["User"] == "65534:65534"


# --- allocation and release on the runner -------------------------------------------------------


class Clock:
    def __init__(self, now: float = 1_760_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Runner:
    def __init__(self, docker, service, clock, http, app):
        self.docker, self.service, self.clock, self.http, self.app = (
            docker,
            service,
            clock,
            http,
            app,
        )

    async def post(self, **fields):
        return await self.http.post("/sandboxes", json={**CREATE, **fields})

    async def create(self, **fields) -> str:
        response = await self.post(**fields)
        assert response.status_code == 201, response.text
        return response.json()["sandbox_id"]


def _service(docker, clock, gpus):
    service = SandboxService(
        EmulatedHandle(docker), runtime="runc", max_output_bytes=1024, clock=clock
    )
    service.gpus = list(gpus)
    return service


@pytest_asyncio.fixture
async def runner(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    clock = Clock()
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=clock.now)
    two = [
        GpuDevice("nvidia:0", GpuVendor.NVIDIA, "0", "NVIDIA L4", 24576),
        GpuDevice("nvidia:1", GpuVendor.NVIDIA, "1", "NVIDIA L4", 24576),
    ]
    service = _service(docker, clock, two)
    app = create_runner_app(token=TOKEN, service=service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sandbox-runner",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as http:
        yield Runner(docker, service, clock, http, app)
    await docker.close()


def _gpu_of(runner, sandbox_id):
    return runner.docker.by_id[sandbox_id].config["Labels"].get("collhive.gpu")


@pytest.mark.asyncio
async def test_a_gpu_sandbox_gets_one_free_gpu_through_the_device_request(runner):
    response = await runner.post(gpu="nvidia", session_id="s1")
    assert response.status_code == 201, response.text
    info = response.json()
    assert info["gpu_id"] == "nvidia:0"
    config = runner.docker.by_id[info["sandbox_id"]].config
    assert config["HostConfig"]["DeviceRequests"][0]["DeviceIDs"] == ["0"]
    assert config["Labels"]["collhive.gpu"] == "nvidia:0"
    second = await runner.post(gpu="any", session_id="s2")
    assert second.json()["gpu_id"] == "nvidia:1"
    # A sandbox without a GPU is today's body and carries none.
    plain = await runner.create(session_id="s3")
    assert "DeviceRequests" not in runner.docker.by_id[plain].config["HostConfig"]
    assert _gpu_of(runner, plain) is None


@pytest.mark.asyncio
async def test_with_no_free_gpu_the_create_is_refused_gpu_busy_and_nothing_is_created(runner):
    await runner.create(gpu="any", session_id="s1")
    await runner.create(gpu="any", session_id="s2")
    before = set(runner.docker.by_id)
    response = await runner.post(gpu="any", session_id="s3")
    assert response.status_code == 409
    assert response.json() == {
        "detail": {
            "code": "gpu_busy",
            "message": "All 2 GPUs on this runner are in use; try again when a session ends.",
        }
    }
    assert set(runner.docker.by_id) == before
    # A sandbox without a GPU is unaffected.
    await runner.create(session_id="s4")


@pytest.mark.asyncio
async def test_the_gpu_is_free_again_when_its_sandbox_is_removed(runner):
    first = await runner.create(gpu="any", session_id="s1")
    await runner.create(gpu="any", session_id="s2")
    assert (await runner.post(gpu="any", session_id="s3")).status_code == 409
    assert (await runner.http.delete(f"/sandboxes/{first}")).status_code == 200
    assert (await runner.post(gpu="any", session_id="s3")).json()["gpu_id"] == "nvidia:0"


@pytest.mark.asyncio
async def test_the_gpu_is_free_again_when_the_sweep_removes_an_expired_sandbox(runner):
    await runner.create(gpu="any", session_id="s1")
    await runner.create(gpu="any", session_id="s2")
    runner.clock.now += 901  # idle past the lease
    assert len(await runner.service.sweep()) == 2
    assert (await runner.post(gpu="any", session_id="s3")).status_code == 201


@pytest.mark.asyncio
async def test_a_restarted_runner_rebuilds_who_holds_which_gpu_from_docker_labels(runner):
    await runner.create(gpu="any", session_id="s1")  # nvidia:0
    restarted = _service(runner.docker, runner.clock, runner.service.gpus)  # no memory of it
    report = await restarted.gpu_report()
    assert [(g.id, g.held_by is not None) for g in report] == [
        ("nvidia:0", True),
        ("nvidia:1", False),
    ]
    held = report[0].held_by
    assert (held.environment_id, held.session_id) == (ENV_ID, "s1")
    created = await restarted.create(
        CreateSandboxRequest.model_validate({**CREATE, "gpu": "any", "session_id": "s2"})
    )
    assert created.gpu_id == "nvidia:1"
    with pytest.raises(Exception) as busy:
        await restarted.create(
            CreateSandboxRequest.model_validate({**CREATE, "gpu": "any", "session_id": "s3"})
        )
    assert busy.value.detail["code"] == "gpu_busy"


@pytest.mark.asyncio
async def test_two_starts_at_once_for_one_gpu_give_it_to_exactly_one(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    clock = Clock()
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=clock.now)
    service = _service(docker, clock, [NVIDIA_GPU])
    requests = [
        CreateSandboxRequest.model_validate({**CREATE, "gpu": "any", "session_id": f"s{n}"})
        for n in range(4)
    ]
    results = await asyncio.gather(*(service.create(r) for r in requests), return_exceptions=True)
    ok = [r for r in results if not isinstance(r, Exception)]
    assert len(ok) == 1 and ok[0].gpu_id == "nvidia:0"
    assert all(
        getattr(r, "detail", {}).get("code") == "gpu_busy"
        for r in results
        if isinstance(r, Exception)
    )
    assert sum(1 for c in docker.by_id.values() if c.config["Labels"].get("collhive.gpu")) == 1
    await docker.close()


@pytest.mark.asyncio
async def test_a_vendor_request_takes_only_that_vendor(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    clock = Clock()
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=clock.now)
    service = _service(docker, clock, [NVIDIA_GPU, AMD_GPU])
    amd = await service.create(
        CreateSandboxRequest.model_validate({**CREATE, "gpu": "amd", "session_id": "a"})
    )
    assert amd.gpu_id == "amd:renderD129"
    devices = docker.by_id[amd.sandbox_id].config["HostConfig"]["Devices"]
    assert [d["PathOnHost"] for d in devices] == ["/dev/kfd", "/dev/dri/renderD129"]
    with pytest.raises(Exception) as busy:
        await service.create(
            CreateSandboxRequest.model_validate({**CREATE, "gpu": "amd", "session_id": "b"})
        )
    assert busy.value.detail == {
        "code": "gpu_busy",
        "message": "All 1 AMD GPU on this runner are in use; try again when a session ends.",
    }
    nvidia = await service.create(
        CreateSandboxRequest.model_validate({**CREATE, "gpu": "nvidia", "session_id": "c"})
    )
    assert nvidia.gpu_id == "nvidia:0"
    await docker.close()


@pytest.mark.asyncio
async def test_a_runner_with_no_such_gpu_refuses_gpu_unavailable(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=1)
    for gpus, wanted, kind in (([], "any", "GPU"), ([NVIDIA_GPU], "amd", "AMD GPU")):
        service = _service(docker, Clock(), gpus)
        with pytest.raises(Exception) as refused:
            await service.create(CreateSandboxRequest.model_validate({**CREATE, "gpu": wanted}))
        assert refused.value.status == 409
        assert refused.value.detail == {
            "code": "gpu_unavailable",
            "message": f"There is no {kind} on this runner.",
        }
    assert not docker.by_id
    await docker.close()


@pytest.mark.asyncio
async def test_gvisor_with_a_gpu_request_is_refused_and_nothing_is_created(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=1)
    service = SandboxService(EmulatedHandle(docker), runtime="runsc", max_output_bytes=1024)
    service.gpus = [NVIDIA_GPU]
    with pytest.raises(Exception) as refused:
        await service.create(CreateSandboxRequest.model_validate({**CREATE, "gpu": "nvidia"}))
    assert refused.value.detail["code"] == "gpu_unavailable"
    assert "runc only" in refused.value.detail["message"]
    assert not docker.by_id
    # Without a GPU, gVisor still works.
    plain = await service.create(CreateSandboxRequest.model_validate(CREATE))
    assert plain.gpu_id is None
    await docker.close()


@pytest.mark.asyncio
async def test_a_gpu_sandbox_on_an_internet_network_keeps_the_egress_rules(runner):
    from backend.sandbox_runner.docker_backend import SandboxEgress  # noqa: F401  (the seam)

    # Egress needs a proxy this emulation does not run: the refusal comes before any GPU is used.
    response = await runner.post(gpu="any", internet_access=True)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "egress_unavailable"
    assert not any(c.config["Labels"].get("collhive.gpu") for c in runner.docker.by_id.values())


# --- the wire ---------------------------------------------------------------------------------


def test_the_schema_defaults_gpu_to_none_and_refuses_unknown_kinds_and_services():
    assert CreateSandboxRequest.model_validate(CREATE).gpu == "none"
    for kind in ("any", "nvidia", "amd", "intel"):
        assert CreateSandboxRequest.model_validate({**CREATE, "gpu": kind}).gpu == kind
    with pytest.raises(ValidationError):
        CreateSandboxRequest.model_validate({**CREATE, "gpu": "matrox"})
    with pytest.raises(ValidationError, match="a service sandbox gets no GPU"):
        CreateSandboxRequest.model_validate(
            {**CREATE, "gpu": "any", "service": {"max_concurrent_calls": 1}}
        )


def test_the_request_sends_gpu_only_when_it_is_not_none():
    plain = _create_body(CreateSandboxRequest.model_validate(CREATE))
    assert "gpu" not in plain
    assert plain == _create_body(CreateSandboxRequest.model_validate({**CREATE, "gpu": "none"}))
    assert (
        _create_body(CreateSandboxRequest.model_validate({**CREATE, "gpu": "amd"}))["gpu"] == "amd"
    )


def _client(body, status):
    return SandboxRunnerClient(
        "http://sandbox-runner:8100",
        "tok",
        name="Render box",
        transport=httpx2.MockTransport(lambda r: httpx2.Response(status, json=body)),
    )


@pytest.mark.asyncio
async def test_a_runner_that_predates_gpu_sandboxes_is_named():
    unknown = {
        "detail": [{"type": "extra_forbidden", "loc": ["body", "gpu"], "msg": "not permitted"}]
    }
    request = CreateSandboxRequest.model_validate({**CREATE, "gpu": "nvidia"})
    with pytest.raises(SandboxRunnerPredatesGpuClientError) as raised:
        await _client(unknown, 422).create_sandbox(request)
    assert str(raised.value) == "The sandbox runner «Render box» predates GPU sandboxes; update it."
    # Another unknown field, another type, or another status stays the generic error.
    other_field = {"detail": [{"type": "extra_forbidden", "loc": ["body", "cpus"], "msg": "x"}]}
    wrong_type = {"detail": [{"type": "string_type", "loc": ["body", "gpu"], "msg": "x"}]}
    other_literal = {"detail": [{"type": "literal_error", "loc": ["body", "cpus"], "msg": "x"}]}
    for body, status in (
        (other_field, 422),
        (wrong_type, 422),
        (other_literal, 422),
        (unknown, 400),
    ):
        with pytest.raises(SandboxRunnerRequestError) as generic:
            await _client(body, status).create_sandbox(request)
        assert not isinstance(generic.value, SandboxRunnerPredatesGpuClientError), (body, status)


@pytest.mark.asyncio
async def test_the_runners_gpu_refusals_reach_the_caller_naming_the_runner():
    request = CreateSandboxRequest.model_validate({**CREATE, "gpu": "any"})
    busy = {
        "detail": {
            "code": "gpu_busy",
            "message": "All 2 GPUs on this runner are in use; try again when a session ends.",
        }
    }
    with pytest.raises(SandboxGpuBusyClientError) as raised:
        await _client(busy, 409).create_sandbox(request)
    assert (
        str(raised.value) == "All 2 GPUs on «Render box» are in use; try again when a session ends."
    )
    none = {"detail": {"code": "gpu_unavailable", "message": "There is no GPU on this runner."}}
    with pytest.raises(SandboxGpuUnavailableClientError) as unavailable:
        await _client(none, 409).create_sandbox(request)
    assert str(unavailable.value) == "There is no GPU on «Render box»."
    # A client with no name keeps the runner's own words.
    unnamed = SandboxRunnerClient(
        "http://sandbox-runner:8100",
        "tok",
        transport=httpx2.MockTransport(lambda r: httpx2.Response(409, json=busy)),
    )
    with pytest.raises(SandboxGpuBusyClientError) as plain:
        await unnamed.create_sandbox(request)
    assert str(plain.value).startswith("All 2 GPUs on this runner are in use")


@pytest.mark.asyncio
async def test_healthz_reports_the_gpus_and_who_holds_each(runner):
    await runner.create(gpu="nvidia", session_id="s1")
    body = (await runner.http.get("/healthz")).json()
    assert [g["id"] for g in body["gpus"]] == ["nvidia:0", "nvidia:1"]
    assert body["gpus"][0] == {
        "id": "nvidia:0",
        "vendor": "nvidia",
        "model": "NVIDIA L4",
        "memory_mib": 24576,
        "index": None,
        "held_by": {
            "sandbox_id": next(iter(runner.docker.by_id)),
            "environment_id": ENV_ID,
            "session_id": "s1",
        },
    }
    assert body["gpus"][1]["held_by"] is None


@pytest.mark.asyncio
async def test_a_runner_with_no_gpu_reports_an_empty_list(tmp_path):
    docker = EmulatedDocker(tmp_path)
    app = create_runner_app(
        token=TOKEN,
        service=SandboxService(EmulatedHandle(docker), runtime="runc", max_output_bytes=1024),
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://r") as c:
        body = (await c.get("/healthz", headers={"Authorization": f"Bearer {TOKEN}"})).json()
    assert body["gpus"] == []


# --- the boot refusal -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_lifespan_refuses_to_start_when_a_gpu_fails_its_check_and_logs_why(
    tmp_path, caplog
):
    probe = FakeProbe().when(lambda b: True, ProbeResult(9, "Failed to initialize NVML"))
    service = SandboxService(
        EmulatedHandle(EmulatedDocker(tmp_path)),
        runtime="runc",
        max_output_bytes=1024,
        gpu_setting=parse_gpu_setting("nvidia:0"),
        gpu_probe=probe,
    )
    app = create_runner_app(token=TOKEN, service=service, sweep_interval=3600)
    with caplog.at_level("CRITICAL", logger="backend.sandbox_runner.app"):
        with pytest.raises(GpuCheckError, match="nvidia:0 failed its check"):
            async with app.router.lifespan_context(app):
                pytest.fail("the runner must not start")
    assert any("refusing to start" in r.getMessage() for r in caplog.records)
    assert service._handle.closed


@pytest.mark.asyncio
async def test_the_lifespan_verifies_and_offers_the_checked_gpus(tmp_path):
    probe = FakeProbe().when(_is_nvidia("0"), ProbeResult(0, f"0, {UUID_A}, NVIDIA L4, 23034\n"))
    service = SandboxService(
        EmulatedHandle(EmulatedDocker(tmp_path)),
        runtime="runc",
        max_output_bytes=1024,
        gpu_setting=parse_gpu_setting("nvidia:0"),
        gpu_probe=probe,
    )
    app = create_runner_app(token=TOKEN, service=service, sweep_interval=3600)
    async with app.router.lifespan_context(app):
        assert [g.id for g in service.gpus] == [f"nvidia:{UUID_A}"]


@pytest.mark.asyncio
async def test_gpus_set_with_docker_down_refuses_and_none_does_not(tmp_path):
    down = SandboxService(
        EmulatedHandle(EmulatedDocker(tmp_path), reachable=False),
        runtime="runc",
        max_output_bytes=1024,
        gpu_setting=parse_gpu_setting("all"),
        gpu_probe=FakeProbe(),
    )
    with pytest.raises(GpuCheckError, match="Docker is not reachable"):
        await down.verify_gpus()
    quiet = SandboxService(
        EmulatedHandle(EmulatedDocker(tmp_path), reachable=False),
        runtime="runc",
        max_output_bytes=1024,
    )
    await quiet.verify_gpus()
    assert quiet.gpus == []


# --- one physical GPU is offered once --------------------------------------


def test_two_entries_for_one_nvidia_gpu_refuse_boot_naming_both():
    row = f"0, {UUID_A}, NVIDIA L4, 23034\n"
    probe = (
        FakeProbe()
        .when(_is_nvidia("0"), ProbeResult(0, row))
        .when(_is_nvidia(UUID_A), ProbeResult(0, row))
    )
    with pytest.raises(GpuCheckError) as raised:
        _check(parse_gpu_setting(f"nvidia:0,nvidia:{UUID_A}"), probe)
    message = str(raised.value)
    assert "nvidia:0 and nvidia:" + UUID_A in message and "same GPU" in message


def test_two_amd_entries_for_one_pci_device_refuse_boot_naming_both():
    probe = (
        FakeProbe()
        .when(_is_amd_read("renderD128"), _amd_read_output(pci="0000:03:00.0"))
        .when(_is_amd_open("renderD128"), ProbeResult(0, "opened\n"))
        .when(_is_amd_read("renderD129"), _amd_read_output(pci="0000:03:00.0"))
        .when(_is_amd_open("renderD129"), ProbeResult(0, "opened\n"))
    )
    with pytest.raises(GpuCheckError, match="amd:renderD128 and amd:renderD129 are the same GPU"):
        _check(parse_gpu_setting("amd:renderD128,amd:renderD129"), probe)


def test_two_different_gpus_pass_and_use_their_uuids():
    probe = (
        FakeProbe()
        .when(_is_nvidia("0"), ProbeResult(0, f"0, {UUID_A}, L4, 1\n"))
        .when(_is_nvidia("1"), ProbeResult(0, f"1, {UUID_B}, L4, 1\n"))
    )
    gpus = _check(parse_gpu_setting("nvidia:0,nvidia:1"), probe)
    assert [g.id for g in gpus] == [f"nvidia:{UUID_A}", f"nvidia:{UUID_B}"]
    assert [g.index for g in gpus] == ["0", "1"]


@pytest.mark.asyncio
async def test_a_sandbox_labelled_with_the_old_index_spelling_still_holds_its_gpu(runner):
    """Across the change to UUID ids: a live sandbox labelled `nvidia:0` keeps GPU 0 held, so it
    is not handed out a second time while that sandbox lives."""
    runner.service.gpus = [
        GpuDevice(
            f"nvidia:{UUID_A}",
            GpuVendor.NVIDIA,
            UUID_A,
            "NVIDIA L4",
            24576,
            index="0",
            aliases=("nvidia:0",),
        ),
    ]
    old = await runner.create(gpu="any", session_id="old")
    # Rewrite its label as an older runner wrote it.
    runner.docker.by_id[old].config["Labels"]["collhive.gpu"] = "nvidia:0"
    report = await runner.service.gpu_report()
    assert report[0].held_by is not None and report[0].held_by.sandbox_id == old
    refused = await runner.post(gpu="any", session_id="new")
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "gpu_busy"


@pytest.mark.asyncio
async def test_a_probe_container_is_marked_and_a_boot_removes_this_runners_leftovers(tmp_path):
    docker = EmulatedDocker(tmp_path)
    mine = {"collhive.gpu_probe": "true", "collhive.runner_id": "default"}
    other = {"collhive.gpu_probe": "true", "collhive.runner_id": "other"}
    leftover = await docker.containers.create(config={"Labels": mine})
    foreign = await docker.containers.create(config={"Labels": other})
    sandbox = await docker.containers.create(config={"Labels": {"collhive.managed": "true"}})
    # A sandbox whose image carries the probe label (Docker copies image labels) is not a probe.
    inherited = await docker.containers.create(
        config={"Labels": {**mine, "collhive.managed": "true"}}
    )
    seen: list[dict] = []

    async def probe(body):
        seen.append(body)
        return ProbeResult(0, f"0, {UUID_A}, NVIDIA L4, 23034\n")

    service = SandboxService(
        EmulatedHandle(docker),
        runtime="runc",
        max_output_bytes=1024,
        gpu_setting=parse_gpu_setting("nvidia:0"),
        gpu_probe=probe,
    )
    await service.verify_gpus()
    assert leftover.removed and not foreign.removed and not sandbox.removed
    assert not inherited.removed
    assert len(service.gpus) == 1


@pytest.mark.asyncio
async def test_the_docker_probe_labels_its_container(tmp_path):
    docker = EmulatedDocker(tmp_path)
    created: list[dict] = []
    real_create = docker.containers.create

    async def create(*, config):
        created.append(config)
        raise DockerError(500, "stop here")

    docker.containers.create = create  # type: ignore[method-assign]
    docker.images.add("debian:trixie-slim", created=1)
    service = SandboxService(EmulatedHandle(docker), runtime="runc", max_output_bytes=1024)
    with pytest.raises(ProbeFailedError):
        await service._docker_probe(nvidia_probe_body(["0"]))
    assert created[0]["Labels"] == {"collhive.gpu_probe": "true", "collhive.runner_id": "default"}
    _ = real_create
