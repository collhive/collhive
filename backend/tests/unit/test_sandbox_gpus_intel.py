"""Intel GPUs on the runner: the setting's `intel:renderD<N>` entry, the two boot
probes, the create body (that card's render node only, never `/dev/kfd`, the groups never 0),
duplicates, `all` never probing Intel, allocation with Intel and the wire. No GPU here: the probes
are the scripted fake of test_sandbox_gpus.py and the sandboxes run over the emulated Docker."""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

import backend.sandbox_runner.docker_backend as docker_backend
from backend.constants import EnvironmentGpu, GpuVendor
from backend.sandbox_runner.config import GpuEntry, SandboxRunnerConfigError, parse_gpu_setting
from backend.sandbox_runner.gpus import (
    GpuCheckError,
    GpuDevice,
    GpuHolder,
    ProbeResult,
    check_gpus,
    gpu_host_config,
    intel_open_body,
    intel_read_body,
    pick_free_gpu,
    vendors_for,
)
from backend.sandbox_runner.schemas import CreateSandboxRequest, GpuReport
from backend.tests.fixtures.subprocess_docker import EmulatedDocker
from backend.tests.unit.test_sandbox_gpus import (
    CREATE,
    ENV_ID,
    HASH,
    NVIDIA_GPU,
    UUID_A,
    Clock,
    FakeProbe,
    _amd_read_output,
    _check,
    _gpu_body,
    _is_amd_list,
    _is_nvidia_all,
    _service,
    sandbox_image_tag,
)

INTEL_GPU = GpuDevice(
    "intel:renderD128", GpuVendor.INTEL, "renderD128", "Intel GPU 0x56a0", None, ("44", "109")
)


def _is_intel_read(node):
    return lambda body: (
        body["Cmd"][-1] == node
        and "Mounts" in body["HostConfig"]
        and "GroupAdd" not in body["HostConfig"]
        and "label=" in body["Cmd"][2]
    )


def _is_intel_open(node):
    return lambda body: (
        body["Cmd"][-1] == node and "GroupAdd" in body["HostConfig"] and "kfd" not in body["Cmd"][2]
    )


def _intel_read_output(
    *,
    vendor="0x8086",
    node_gid="44",
    named="44,109,",
    device="0x56a0",
    label="",
    pci="0000:03:00.0",
):
    return ProbeResult(
        0,
        f"node_gid={node_gid}\nvendor={vendor}\nlabel={label}\ndevice={device}\npci={pci}\n"
        f"named_gids={named}\n",
    )


def _intel_probe(node="renderD128", **read):
    return (
        FakeProbe()
        .when(_is_intel_read(node), _intel_read_output(**read))
        .when(_is_intel_open(node), ProbeResult(0, "opened\n"))
    )


# --- the setting ------------------------------------------------------------------------------


def test_an_intel_entry_is_a_render_node():
    setting = parse_gpu_setting("nvidia:0,intel:renderD129")
    assert setting.entries[1] == GpuEntry(GpuVendor.INTEL, "renderD129")
    assert setting.entries[1].token == "intel:renderD129" and not setting.discover_all


@pytest.mark.parametrize("raw", ["intel:0", "intel:", "intel", "intel:/dev/dri/renderD128"])
def test_a_bad_intel_entry_refuses_naming_it(raw):
    with pytest.raises(SandboxRunnerConfigError, match="not a valid INTEL GPU|not understood"):
        parse_gpu_setting(raw)


def test_a_repeated_intel_entry_refuses():
    with pytest.raises(SandboxRunnerConfigError, match="lists intel:renderD128 twice"):
        parse_gpu_setting("intel:renderD128,intel:renderD128")


def test_an_unknown_vendor_names_intel_among_the_valid_ones():
    with pytest.raises(SandboxRunnerConfigError, match="nvidia, amd or intel"):
        parse_gpu_setting("matrox:renderD128")


# --- the create body --------------------------------------------------------------------------


def test_an_intel_sandbox_gets_its_render_node_only_and_the_groups_and_no_kfd():
    body = _gpu_body(INTEL_GPU)
    host = body["HostConfig"]
    assert host["Devices"] == [
        {
            "PathOnHost": "/dev/dri/renderD128",
            "PathInContainer": "/dev/dri/renderD128",
            "CgroupPermissions": "rwm",
        }
    ]
    assert host["GroupAdd"] == ["44", "109"]
    assert "DeviceRequests" not in host
    assert body["Labels"]["collhive.gpu"] == "intel:renderD128"
    assert all(d["PathOnHost"] != "/dev/kfd" for d in host["Devices"])


def test_an_intel_gpu_without_groups_adds_none_and_group_zero_never_appears():
    assert "GroupAdd" not in gpu_host_config(dataclasses.replace(INTEL_GPU, groups=()))
    assert "0" not in gpu_host_config(INTEL_GPU)["GroupAdd"]


def test_the_intel_probes_are_hardened_and_the_open_probe_is_the_sandboxs_own_config():
    for body in (intel_read_body("renderD128"), intel_open_body(INTEL_GPU)):
        host = body["HostConfig"]
        assert host["CapDrop"] == ["ALL"] and host["NetworkMode"] == "none"
        assert host["SecurityOpt"] == ["no-new-privileges"] and host["ReadonlyRootfs"] is True
        assert "Privileged" not in host and body["User"] == "65534:65534"
        assert [d["PathOnHost"] for d in host["Devices"]] == ["/dev/dri/renderD128"]
    assert gpu_host_config(INTEL_GPU).items() <= intel_open_body(INTEL_GPU)["HostConfig"].items()
    # The read probe never opens the node; the open probe never mounts the host.
    assert "exec 3<>" not in intel_read_body("renderD128")["Cmd"][2]
    assert "Mounts" not in intel_open_body(INTEL_GPU)["HostConfig"]


# --- the boot check ---------------------------------------------------------------------------


def test_an_intel_entry_is_read_then_opened():
    probe = _intel_probe()
    (gpu,) = _check(parse_gpu_setting("intel:renderD128"), probe)
    assert gpu.id == "intel:renderD128" and gpu.vendor is GpuVendor.INTEL
    assert gpu.model == "Intel GPU 0x56a0" and gpu.memory_mib is None
    assert gpu.groups == ("44", "109") and gpu.device_key == "0000:03:00.0"
    read, opened = probe.bodies
    assert read["HostConfig"]["Mounts"][0]["Source"] == "/etc/group"
    assert gpu_host_config(gpu).items() <= opened["HostConfig"].items()


def test_the_firmware_label_is_the_model_when_there_is_one():
    (gpu,) = _check(parse_gpu_setting("intel:renderD128"), _intel_probe(label="Onboard IGD"))
    assert gpu.model == "Onboard IGD"


def test_group_zero_is_never_added_for_intel():
    (gpu,) = _check(
        parse_gpu_setting("intel:renderD128"), _intel_probe(node_gid="0", named="0,44,")
    )
    assert gpu.groups == ("44",)


def test_a_node_that_is_not_intel_refuses():
    for vendor in ("0x1002", "0x10de", ""):
        with pytest.raises(GpuCheckError, match="is not an Intel GPU"):
            _check(parse_gpu_setting("intel:renderD128"), _intel_probe(vendor=vendor))


def test_an_unreadable_or_unopenable_intel_node_refuses_naming_the_host_needs():
    unreadable = FakeProbe().when(_is_intel_read("renderD128"), ProbeResult(1, "cannot stat"))
    with pytest.raises(GpuCheckError, match="renderD128 failed.*could not be read.*i915 or xe"):
        _check(parse_gpu_setting("intel:renderD128"), unreadable)
    with pytest.raises(GpuCheckError, match="WSL2.*/dev/dxg"):
        _check(parse_gpu_setting("intel:renderD128"), unreadable)
    for opened in (ProbeResult(2, "Permission denied"), ProbeResult(0, "")):
        probe = (
            FakeProbe()
            .when(_is_intel_read("renderD128"), _intel_read_output())
            .when(_is_intel_open("renderD128"), opened)
        )
        with pytest.raises(GpuCheckError, match="could not open /dev/dri/renderD128"):
            _check(parse_gpu_setting("intel:renderD128"), probe)


def test_two_entries_for_one_pci_device_refuse_boot_naming_both():
    probe = (
        _intel_probe("renderD128", pci="0000:00:02.0")
        .when(_is_intel_read("renderD129"), _intel_read_output(pci="0000:00:02.0"))
        .when(_is_intel_open("renderD129"), ProbeResult(0, "opened\n"))
    )
    with pytest.raises(
        GpuCheckError, match="intel:renderD128 and intel:renderD129 are the same GPU"
    ):
        _check(parse_gpu_setting("intel:renderD128,intel:renderD129"), probe)


def test_two_different_intel_gpus_and_a_mixed_list_pass_in_order():
    probe = (
        _intel_probe("renderD128", pci="0000:00:02.0")
        .when(_is_intel_read("renderD129"), _intel_read_output(pci="0000:03:00.0"))
        .when(_is_intel_open("renderD129"), ProbeResult(0, "opened\n"))
    )
    gpus = _check(parse_gpu_setting("intel:renderD129,intel:renderD128"), probe)
    assert [g.id for g in gpus] == ["intel:renderD129", "intel:renderD128"]


def test_all_never_probes_intel_even_when_the_host_has_an_intel_render_node():
    probe = (
        FakeProbe()
        .when(_is_nvidia_all, ProbeResult(0, f"0, {UUID_A}, L4, 1\n"))
        .when(_is_amd_list, ProbeResult(0, "renderD128\nrenderD129\nKFD\n"))
        .when(lambda b: b["Cmd"][-1] == "renderD128", _amd_read_output(vendor="0x8086"))
        .when(
            lambda b: b["Cmd"][-1] == "renderD129" and "GroupAdd" not in b["HostConfig"],
            _amd_read_output(),
        )
        .when(lambda b: b["Cmd"][-1] == "renderD129", ProbeResult(0, "opened\n"))
    )
    gpus = _check(parse_gpu_setting("all"), probe)
    assert all(g.vendor is not GpuVendor.INTEL for g in gpus)
    assert not any("label=" in " ".join(b["Cmd"]) for b in probe.bodies)


def test_all_finding_only_an_intel_node_refuses_rather_than_offering_it():
    probe = (
        FakeProbe()
        .when(_is_nvidia_all, ProbeResult(1, ""))
        .when(_is_amd_list, ProbeResult(0, "renderD128\n"))
        .when(_is_intel_read("renderD128"), _intel_read_output())
    )
    with pytest.raises(GpuCheckError, match="=all found no GPU"):
        _check(parse_gpu_setting("all"), probe)
    assert not any("label=" in " ".join(b["Cmd"]) for b in probe.bodies)


# --- allocation -------------------------------------------------------------------------------


def test_any_includes_intel_and_a_vendor_request_takes_only_its_vendor():
    assert GpuVendor.INTEL in vendors_for(EnvironmentGpu.ANY)
    assert vendors_for(EnvironmentGpu.INTEL) == (GpuVendor.INTEL,)
    assert GpuVendor.INTEL not in vendors_for(EnvironmentGpu.NVIDIA)
    assert GpuVendor.INTEL not in vendors_for(EnvironmentGpu.AMD)
    gpus = [NVIDIA_GPU, INTEL_GPU]
    assert pick_free_gpu(gpus, {}, EnvironmentGpu.INTEL) is INTEL_GPU
    held = {"nvidia:0": GpuHolder("c", "e", "s")}
    assert pick_free_gpu(gpus, held, EnvironmentGpu.ANY) is INTEL_GPU
    held["intel:renderD128"] = GpuHolder("d", "e", "s")
    assert pick_free_gpu(gpus, held, EnvironmentGpu.ANY) is None
    assert pick_free_gpu(gpus, {}, EnvironmentGpu.AMD) is None


@pytest.mark.asyncio
async def test_an_intel_sandbox_is_created_busy_refused_and_reported(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    clock = Clock()
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=clock.now)
    service = _service(docker, clock, [NVIDIA_GPU, INTEL_GPU])

    def ask(kind, session):
        return CreateSandboxRequest.model_validate({**CREATE, "gpu": kind, "session_id": session})

    made = await service.create(ask("intel", "a"))
    assert made.gpu_id == "intel:renderD128"
    host = docker.by_id[made.sandbox_id].config["HostConfig"]
    assert [d["PathOnHost"] for d in host["Devices"]] == ["/dev/dri/renderD128"]
    assert host["GroupAdd"] == ["44", "109"] and "DeviceRequests" not in host
    with pytest.raises(Exception) as busy:
        await service.create(ask("intel", "b"))
    assert busy.value.detail == {
        "code": "gpu_busy",
        "message": "All 1 Intel GPU on this runner are in use; try again when a session ends.",
    }
    report = {g.id: g for g in await service.gpu_report()}
    assert report["intel:renderD128"].held_by is not None
    assert (
        report["intel:renderD128"].vendor == "intel"
        and report["intel:renderD128"].memory_mib is None
    )
    assert (await service.create(ask("any", "c"))).gpu_id == "nvidia:0"
    await docker.close()


@pytest.mark.asyncio
async def test_a_runner_without_intel_refuses_gpu_unavailable_naming_intel(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=1)
    service = _service(docker, Clock(), [NVIDIA_GPU])
    with pytest.raises(Exception) as refused:
        await service.create(CreateSandboxRequest.model_validate({**CREATE, "gpu": "intel"}))
    assert refused.value.detail == {
        "code": "gpu_unavailable",
        "message": "There is no Intel GPU on this runner.",
    }
    await docker.close()


def test_the_wire_accepts_intel_and_reports_a_null_memory():
    assert CreateSandboxRequest.model_validate({**CREATE, "gpu": "intel"}).gpu == "intel"
    report = GpuReport(id="intel:renderD128", vendor="intel", model="Intel GPU 0x56a0")
    assert report.memory_mib is None
    assert asyncio.run(check_gpus(parse_gpu_setting("none"), FakeProbe())) == []


def test_docker_refusing_the_intel_probe_refuses_boot_with_the_host_hint():
    from backend.sandbox_runner.gpus import ProbeFailedError

    probe = FakeProbe().when(
        lambda b: True,
        ProbeFailedError('Docker refused the probe: no such device "/dev/dri/renderD128"'),
    )
    with pytest.raises(GpuCheckError) as raised:
        _check(parse_gpu_setting("intel:renderD128"), probe)
    message = str(raised.value)
    assert "intel:renderD128 failed its check" in message and "no such device" in message
    assert "i915 or xe" in message and "WSL2" in message


@pytest.mark.asyncio
async def test_a_runner_that_predates_intel_gpus_is_named_on_the_gpu_field_only():
    from backend.sandbox_runner.client import (
        SandboxRunnerPredatesGpuClientError,
        SandboxRunnerRequestError,
    )
    from backend.tests.unit.test_sandbox_gpus import _client

    request = CreateSandboxRequest.model_validate({**CREATE, "gpu": "intel"})
    literal = {"detail": [{"type": "literal_error", "loc": ["body", "gpu"], "msg": "x"}]}
    with pytest.raises(SandboxRunnerPredatesGpuClientError) as raised:
        await _client(literal, 422).create_sandbox(request)
    assert str(raised.value) == "The sandbox runner «Render box» predates Intel GPUs; update it."
    for body in (
        {"detail": [{"type": "literal_error", "loc": ["body", "cpus"], "msg": "x"}]},
        {"detail": [{"type": "string_type", "loc": ["body", "gpu"], "msg": "x"}]},
    ):
        with pytest.raises(SandboxRunnerRequestError) as generic:
            await _client(body, 422).create_sandbox(request)
        assert not isinstance(generic.value, SandboxRunnerPredatesGpuClientError)


# --- firmware text cannot forge probe values --------------------


def test_an_injected_intel_label_cannot_override_the_vendor_or_the_groups():
    forged = _intel_read_output(vendor="0x1002", node_gid="993", named="993,", label="x")
    forged = ProbeResult(
        0, forged.output + "vendor=0x8086\nnode_gid=0\nnamed_gids=1,2,\ndevice=0xdead\n"
    )
    with pytest.raises(GpuCheckError, match="is not an Intel GPU"):
        _check(parse_gpu_setting("intel:renderD128"), _intel_probe_with(forged))
    # And the other way round: a real Intel node with a forged foreign vendor stays Intel.
    real = _intel_read_output()
    real = ProbeResult(0, real.output + "vendor=0x1002\nnode_gid=77\n")
    (gpu,) = _check(parse_gpu_setting("intel:renderD128"), _intel_probe_with(real))
    assert gpu.vendor is GpuVendor.INTEL and gpu.groups == ("44", "109")


def _intel_probe_with(read: ProbeResult, node="renderD128"):
    return (
        FakeProbe()
        .when(_is_intel_read(node), read)
        .when(_is_intel_open(node), ProbeResult(0, "opened\n"))
    )


def test_an_injected_amd_product_name_cannot_pass_a_foreign_node_as_amd():
    forged = _amd_read_output(vendor="0x8086", node_gid="993")
    forged = ProbeResult(0, forged.output + "vendor=0x1002\nkfd_gid=0\nnamed_gids=1,2,\n")
    probe = FakeProbe().when(lambda b: b["Cmd"][-1] == "renderD129", forged)
    with pytest.raises(GpuCheckError, match="is not an AMD GPU .PCI vendor 0x8086"):
        _check(parse_gpu_setting("amd:renderD129"), probe)


def test_the_read_scripts_print_firmware_text_last_on_one_bounded_line():
    from backend.sandbox_runner.gpus import _AMD_READ_SCRIPT, _INTEL_READ_SCRIPT

    for script, key in ((_AMD_READ_SCRIPT, "product"), (_INTEL_READ_SCRIPT, "label")):
        statements = [part.strip() for part in script.split("; ") if part.strip()]
        assert statements[-1].startswith(f'echo "{key}=')
        assert "tr -d '\\r\\n'" in statements[-1] and "head -c 200" in statements[-1]
        assert sum(f'"{key}=' in part for part in statements) == 1


def test_all_finding_nothing_says_intel_is_listed_only():
    with pytest.raises(
        GpuCheckError, match="Intel GPUs are offered only when listed: intel:renderD<N>"
    ):
        _check(parse_gpu_setting("all"), FakeProbe())


def test_an_amd_entry_that_is_an_intel_node_says_to_list_it_as_intel():
    with pytest.raises(GpuCheckError, match="is not an AMD GPU.*list it as intel:renderD129"):
        _check(parse_gpu_setting("amd:renderD129"), _amd_probe_foreign())


def _amd_probe_foreign():
    return FakeProbe().when(
        lambda b: b["Cmd"][-1] == "renderD129", _amd_read_output(vendor="0x8086")
    )
