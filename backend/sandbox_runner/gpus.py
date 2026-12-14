"""The GPUs a sandbox runner offers its sandboxes (migration 0188).

`SANDBOX_RUNNER_GPUS` (parsed in `config`) says which GPUs the host offers. At boot each one is
checked with a short probe container, so a misconfigured host refuses to start naming the reason
rather than failing a session later:

* NVIDIA: `nvidia-smi` run in a container given that device the way a sandbox is given it (the
  NVIDIA Container Toolkit mounts the tool and the driver's libraries).
* AMD: two probes. The first only reads, with the GPU's two device nodes present but not opened:
  the groups that own them, the host's `render` and `video` group ids, the vendor, the model and
  the memory. The second is the real check: a container built exactly as a sandbox is, with the
  `GroupAdd` the first found, opens `/dev/kfd` and that card's render node.
* Intel (listed only, never discovered by `all`): the same two probes, without
  `/dev/kfd`: the read probe collects the vendor, the device id, the firmware's name for the card
  where it has one and the groups; the open probe opens that card's render node only. Neither
  `i915` nor `xe` documents a sysfs attribute for the card's model or memory (kernel ABI docs:
  sysfs-driver-intel-i915-hwmon, sysfs-driver-intel-xe-*, sysfs-bus-pci), so the model is the PCI
  `label` (firmware name, sysfs-bus-pci) else "Intel GPU <device id>", and the memory is none.

Allocation is the runner's, from Docker alone: a sandbox that holds a GPU carries the label
`collhive.gpu`, so after a restart the holders are read back from the containers and the runner
keeps no state of its own. The request bodies are built here (`gpu_host_config`) so a probe and a
sandbox can never differ.

This module never imports Docker: probes run through a `ProbeRunner`, which `sandboxes` binds to
the runner's Docker client.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from backend.constants import (
    AMD_KFD_DEVICE,
    AMD_RENDER_DIR,
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    ENV_SANDBOX_RUNNER_GPUS,
    ENVIRONMENT_CONTAINER_GID,
    ENVIRONMENT_CONTAINER_UID,
    ENVIRONMENT_LABEL_ENVIRONMENT_ID,
    ENVIRONMENT_LABEL_GPU,
    ENVIRONMENT_LABEL_SESSION_ID,
    NVIDIA_GPU_CAPABILITIES,
    EnvironmentGpu,
    GpuVendor,
)
from backend.sandbox_runner.config import (
    GpuEntry,
    GpuSetting,
    SandboxRunnerConfigError,
)

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024
AMD_PCI_VENDOR_ID = "0x1002"
INTEL_PCI_VENDOR_ID = "0x8086"


@dataclass(frozen=True)
class GpuDevice:
    """A GPU the runner has verified at boot.

    *id* is how CollHive and the label name it, canonical whatever form the setting used: an NVIDIA
    GPU's UUID (`nvidia:GPU-…`), an AMD GPU's render node (`amd:renderD129`). *ref* is what the
    vendor's mechanism takes: the UUID, or the render node name. *groups* are the group ids a
    sandbox needs to open an AMD GPU's nodes (never `0`). *index* is the human-readable NVIDIA
    index, for display. *aliases* are older spellings of *id* (`nvidia:0`, the setting's own
    entry) that a sandbox's label may still carry; *device_key* is the physical device (an AMD
    PCI address) two entries must not share."""

    id: str
    vendor: GpuVendor
    ref: str
    model: str
    memory_mib: int | None
    groups: tuple[str, ...] = ()
    index: str | None = None
    aliases: tuple[str, ...] = ()
    device_key: str = ""


@dataclass(frozen=True)
class GpuHolder:
    """The sandbox that holds a GPU, read from its labels."""

    sandbox_id: str
    environment_id: str
    session_id: str


@dataclass(frozen=True)
class ProbeResult:
    exit_code: int
    output: str


ProbeRunner = Callable[[dict[str, Any]], Awaitable[ProbeResult]]
"""Run one probe container from a create body: its exit code and combined output, the container
removed afterwards. Raises `ProbeFailedError` when Docker could not run it at all."""


class ProbeFailedError(Exception):
    """Docker refused or could not run a probe container (no such driver, a missing device...)."""


class GpuCheckError(SandboxRunnerConfigError):
    """A GPU the host offers failed its boot check; the runner must not start."""


# --- the request bodies ----------------------------------------------------------------------


def gpu_host_config(gpu: GpuDevice) -> dict[str, Any]:
    """The `HostConfig` fields that hand *gpu* to a container, and nothing else.

    NVIDIA: a device request for that one device with the capabilities the toolkit needs; the
    toolkit mounts the driver's user-space libraries. AMD: `/dev/kfd` and that card's render
    node only, plus the groups that let a non-root user open them. Intel: that card's render node
    only (no `/dev/kfd`), plus the groups."""
    if gpu.vendor is GpuVendor.NVIDIA:
        return {
            "DeviceRequests": [
                {
                    "Driver": "nvidia",
                    "DeviceIDs": [gpu.ref],
                    "Capabilities": [list(NVIDIA_GPU_CAPABILITIES)],
                }
            ]
        }
    node = f"{AMD_RENDER_DIR}/{gpu.ref}"
    devices = [{"PathOnHost": node, "PathInContainer": node, "CgroupPermissions": "rwm"}]
    if gpu.vendor is GpuVendor.AMD:
        devices.insert(
            0,
            {
                "PathOnHost": AMD_KFD_DEVICE,
                "PathInContainer": AMD_KFD_DEVICE,
                "CgroupPermissions": "rwm",
            },
        )
    config: dict[str, Any] = {"Devices": devices}
    if gpu.groups:
        config["GroupAdd"] = list(gpu.groups)
    return config


def _probe_body(
    command: Sequence[str],
    *,
    entrypoint: Sequence[str] | None = None,
    host_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """A probe container: hardened like a sandbox (non-root, no capabilities, no network, a
    read-only root), running one fixed command."""
    return {
        "Image": DEFAULT_ENVIRONMENT_BASE_IMAGE,
        "Entrypoint": list(entrypoint) if entrypoint is not None else [],
        "Cmd": list(command),
        "User": f"{ENVIRONMENT_CONTAINER_UID}:{ENVIRONMENT_CONTAINER_GID}",
        "AttachStdin": False,
        "Tty": False,
        "HostConfig": {
            "NetworkMode": "none",
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "ReadonlyRootfs": True,
            "PidsLimit": 64,
            "Memory": 256 * _MIB,
            "MemorySwap": 256 * _MIB,
            **(host_config or {}),
        },
    }


_NVIDIA_QUERY = ("--query-gpu=index,uuid,name,memory.total", "--format=csv,noheader,nounits")


def nvidia_probe_body(device_ids: Sequence[str] | None) -> dict[str, Any]:
    """`nvidia-smi` with one device (or, for `all`, every GPU the toolkit can give: count -1)."""
    request: dict[str, Any] = {
        "Driver": "nvidia",
        "Capabilities": [list(NVIDIA_GPU_CAPABILITIES)],
    }
    if device_ids is None:
        request["Count"] = -1
    else:
        request["DeviceIDs"] = list(device_ids)
    return _probe_body(
        _NVIDIA_QUERY,
        entrypoint=["nvidia-smi"],
        host_config={"DeviceRequests": [request]},
    )


# The AMD read probe: the nodes are present (so `stat` works) but never opened.
_AMD_READ_SCRIPT = (
    'n="$1"; d="/sys/class/drm/$n/device"; '
    'echo "kfd_gid=$(stat -c %g /dev/kfd)"; '
    'echo "node_gid=$(stat -c %g /dev/dri/$n)"; '
    'echo "vendor=$(cat $d/vendor 2>/dev/null)"; '
    'echo "vram=$(cat $d/mem_info_vram_total 2>/dev/null)"; '
    'echo "device=$(cat $d/device 2>/dev/null)"; '
    'echo "pci=$(basename "$(readlink -f $d)")"; '
    "echo \"named_gids=$(grep -E '^(render|video):' /host-group | cut -d: -f3 | tr '\\n' ',')\"; "
    # Firmware-provided text goes LAST, one line, bounded (see `_kv`).
    "echo \"product=$(cat $d/product_name 2>/dev/null | tr -d '\\r\\n' | head -c 200)\""
)
# The AMD open probe: what a sandbox does first, as the same user with the same groups.
_AMD_OPEN_SCRIPT = 'n="$1"; exec 3<>/dev/kfd && exec 4<>"/dev/dri/$n" && echo opened'
_AMD_LIST_SCRIPT = (
    "ls /host-dev/dri 2>/dev/null | grep -E '^renderD[0-9]+$'; test -e /host-dev/kfd && echo KFD"
)


# The Intel read probe: the node is present (so `stat` works) but never opened. `label` is the
# firmware's name of the PCI device (Documentation/ABI/testing/sysfs-bus-pci), present only when
# the firmware names it; neither i915 nor xe exposes a model or memory attribute of its own.
_INTEL_READ_SCRIPT = (
    'n="$1"; d="/sys/class/drm/$n/device"; '
    'echo "node_gid=$(stat -c %g /dev/dri/$n)"; '
    'echo "vendor=$(cat $d/vendor 2>/dev/null)"; '
    'echo "device=$(cat $d/device 2>/dev/null)"; '
    'echo "pci=$(basename "$(readlink -f $d)")"; '
    "echo \"named_gids=$(grep -E '^(render|video):' /host-group | cut -d: -f3 | tr '\\n' ',')\"; "
    # Firmware-provided text goes LAST, one line, bounded (see `_kv`).
    "echo \"label=$(cat $d/label 2>/dev/null | tr -d '\\r\\n' | head -c 200)\""
)
_INTEL_OPEN_SCRIPT = 'n="$1"; exec 3<>"/dev/dri/$n" && echo opened'


def _host_mount(source: str, target: str) -> dict[str, Any]:
    return {"Type": "bind", "Source": source, "Target": target, "ReadOnly": True}


def amd_list_body() -> dict[str, Any]:
    """Which render nodes the host has (names only; nothing is opened)."""
    return _probe_body(
        ["sh", "-c", _AMD_LIST_SCRIPT],
        host_config={"Mounts": [_host_mount("/dev", "/host-dev")]},
    )


def amd_read_body(node: str) -> dict[str, Any]:
    return _probe_body(
        ["sh", "-c", _AMD_READ_SCRIPT, "probe", node],
        host_config={
            "Devices": gpu_host_config(_stub(GpuVendor.AMD, node))["Devices"],
            "Mounts": [_host_mount("/etc/group", "/host-group")],
        },
    )


def amd_open_body(gpu: GpuDevice) -> dict[str, Any]:
    return _probe_body(
        ["sh", "-c", _AMD_OPEN_SCRIPT, "probe", gpu.ref], host_config=gpu_host_config(gpu)
    )


def intel_read_body(node: str) -> dict[str, Any]:
    return _probe_body(
        ["sh", "-c", _INTEL_READ_SCRIPT, "probe", node],
        host_config={
            "Devices": gpu_host_config(_stub(GpuVendor.INTEL, node))["Devices"],
            "Mounts": [_host_mount("/etc/group", "/host-group")],
        },
    )


def intel_open_body(gpu: GpuDevice) -> dict[str, Any]:
    return _probe_body(
        ["sh", "-c", _INTEL_OPEN_SCRIPT, "probe", gpu.ref], host_config=gpu_host_config(gpu)
    )


def _stub(vendor: GpuVendor, node: str) -> GpuDevice:
    return GpuDevice(f"{vendor.value}:{node}", vendor, node, "", None)


# --- the boot check --------------------------------------------------------------------------


def _tail(text: str, limit: int = 400) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else "..." + text[-limit:]


def _refusal(token: str, why: str) -> GpuCheckError:
    return GpuCheckError(f"{ENV_SANDBOX_RUNNER_GPUS}: {token} failed its check: {why}")


async def _run(probe: ProbeRunner, token: str, body: dict[str, Any]) -> ProbeResult:
    try:
        return await probe(body)
    except ProbeFailedError as exc:
        raise _refusal(token, _tail(str(exc))) from exc


def _parse_nvidia(output: str) -> list[tuple[str, str, str, int | None]]:
    """`index, uuid, name, memory` rows (memory in MiB), as `nvidia-smi` printed them."""
    rows = []
    for line in output.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 4 or not parts[1].startswith("GPU-"):
            continue
        memory = parts[-1]
        rows.append(
            (parts[0], parts[1], ",".join(parts[2:-1]), int(memory) if memory.isdigit() else None)
        )
    return rows


_NVIDIA_HOST_HINT = "The host needs the NVIDIA driver and the NVIDIA Container Toolkit."


async def _check_nvidia(probe: ProbeRunner, entry: GpuEntry) -> GpuDevice:
    try:
        result = await probe(nvidia_probe_body([entry.ref]))
    except ProbeFailedError as exc:
        raise _refusal(entry.token, f"{_tail(str(exc))}. {_NVIDIA_HOST_HINT}") from exc
    if result.exit_code != 0:
        raise _refusal(
            entry.token,
            f"nvidia-smi exited {result.exit_code} ({_tail(result.output) or 'no output'}). "
            + _NVIDIA_HOST_HINT,
        )
    rows = _parse_nvidia(result.output)
    if len(rows) != 1:
        raise _refusal(
            entry.token,
            f"nvidia-smi listed {len(rows)} GPUs for one device ({_tail(result.output)}).",
        )
    index, uuid, model, memory = rows[0]
    return _nvidia_device(index, uuid, model, memory, entry.token)


def _nvidia_device(
    index: str, uuid: str, model: str, memory: int | None, *spelled: str
) -> GpuDevice:
    """An NVIDIA GPU by its UUID, the one name that cannot mean two devices; the index and the
    setting's own spelling stay as aliases of old labels."""
    gpu_id = f"nvidia:{uuid[:4]}{uuid[4:].lower()}"
    aliases = tuple(dict.fromkeys(a for a in (f"nvidia:{index}", *spelled) if a != gpu_id))
    return GpuDevice(gpu_id, GpuVendor.NVIDIA, uuid, model, memory, index=index, aliases=aliases)


async def _discover_nvidia(probe: ProbeRunner) -> list[GpuDevice]:
    """Every NVIDIA GPU the toolkit can give, named by UUID; none when there is no NVIDIA runtime
    or no GPU (a failure here is not a refusal: `all` refuses only when it finds nothing at all)."""
    try:
        result = await probe(nvidia_probe_body(None))
    except ProbeFailedError as exc:
        logger.info("GPU discovery: no NVIDIA GPUs (%s)", _tail(str(exc)))
        return []
    if result.exit_code != 0:
        logger.info("GPU discovery: no NVIDIA GPUs (%s)", _tail(result.output))
        return []
    return [
        _nvidia_device(index, uuid, model, memory)
        for index, uuid, model, memory in _parse_nvidia(result.output)
    ]


def _kv(output: str) -> dict[str, str]:
    """`key=value` lines, the FIRST occurrence of a key winning: the probe prints what the host's
    firmware supplies (a product name, a label) last, so text of that kind can never override a
    value printed before it."""
    values: dict[str, str] = {}
    for line in output.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values.setdefault(key.strip(), value.strip())
    return values


def _gids(*sources: str) -> tuple[str, ...]:
    """The distinct numeric group ids in *sources* (each a gid or a comma list), without `0`:
    a sandbox is never added to root's group."""
    found: list[str] = []
    for source in sources:
        for part in source.split(","):
            part = part.strip()
            if part.isdigit() and int(part) != 0 and part not in found:
                found.append(part)
    return tuple(sorted(found, key=int))


async def _check_amd(probe: ProbeRunner, entry: GpuEntry, *, lenient: bool) -> GpuDevice | None:
    """Check one AMD render node. With *lenient* (a discovered node), one that is not an AMD GPU
    returns None instead of refusing: a host's Intel render node is not this setting's business."""
    read = await _run(probe, entry.token, amd_read_body(entry.ref))
    if read.exit_code != 0:
        raise _refusal(
            entry.token,
            f"its device nodes could not be read ({_tail(read.output) or 'no output'}). "
            f"The host needs the amdgpu driver, {AMD_KFD_DEVICE} and /dev/dri/{entry.ref}.",
        )
    values = _kv(read.output)
    if values.get("vendor") != AMD_PCI_VENDOR_ID:
        if lenient:
            return None
        raise _refusal(
            entry.token,
            f"/dev/dri/{entry.ref} is not an AMD GPU (PCI vendor {values.get('vendor') or '?'})."
            + (
                f" It is an Intel GPU: list it as intel:{entry.ref}."
                if values.get("vendor") == INTEL_PCI_VENDOR_ID
                else ""
            ),
        )
    groups = _gids(
        values.get("kfd_gid", ""), values.get("node_gid", ""), values.get("named_gids", "")
    )
    vram = values.get("vram", "")
    product = values.get("product", "")
    device = values.get("device", "")
    gpu = GpuDevice(
        entry.token,
        GpuVendor.AMD,
        entry.ref,
        product or (f"GPU {device}" if device else "GPU"),
        int(vram) // _MIB if vram.isdigit() and int(vram) >= _MIB else None,
        groups,
        device_key=values.get("pci", ""),
    )
    opened = await _run(probe, entry.token, amd_open_body(gpu))
    if opened.exit_code != 0 or "opened" not in opened.output:
        raise _refusal(
            entry.token,
            f"a sandbox could not open {AMD_KFD_DEVICE} and /dev/dri/{entry.ref} "
            f"({_tail(opened.output) or f'exit {opened.exit_code}'}). Check the device "
            "permissions and the render and video groups.",
        )
    return gpu


async def _check_intel(probe: ProbeRunner, entry: GpuEntry) -> GpuDevice:
    """Check one listed Intel render node (never a discovered one: `all` does not look)."""
    hint = (
        f"The host needs the i915 or xe driver and /dev/dri/{entry.ref}. Under WSL2 an "
        "Intel GPU is /dev/dxg, not a render node, and is not supported."
    )
    try:
        read = await probe(intel_read_body(entry.ref))
    except ProbeFailedError as exc:
        raise _refusal(entry.token, f"{_tail(str(exc))}. {hint}") from exc
    if read.exit_code != 0:
        raise _refusal(
            entry.token,
            f"its device node could not be read ({_tail(read.output) or 'no output'}). {hint}",
        )
    values = _kv(read.output)
    if values.get("vendor") != INTEL_PCI_VENDOR_ID:
        raise _refusal(
            entry.token,
            f"/dev/dri/{entry.ref} is not an Intel GPU (PCI vendor {values.get('vendor') or '?'}).",
        )
    device = values.get("device", "")
    gpu = GpuDevice(
        entry.token,
        GpuVendor.INTEL,
        entry.ref,
        values.get("label") or f"Intel GPU {device}".strip(),
        None,
        _gids(values.get("node_gid", ""), values.get("named_gids", "")),
        device_key=values.get("pci", ""),
    )
    opened = await _run(probe, entry.token, intel_open_body(gpu))
    if opened.exit_code != 0 or "opened" not in opened.output:
        raise _refusal(
            entry.token,
            f"a sandbox could not open /dev/dri/{entry.ref} "
            f"({_tail(opened.output) or f'exit {opened.exit_code}'}). Check the device "
            "permissions and the render and video groups.",
        )
    return gpu


async def _discover_amd(probe: ProbeRunner) -> list[GpuDevice]:
    try:
        result = await probe(amd_list_body())
    except ProbeFailedError as exc:
        logger.info("GPU discovery: no AMD GPUs (%s)", _tail(str(exc)))
        return []
    lines = result.output.split()
    if result.exit_code != 0 or "KFD" not in lines:
        return []
    found = []
    for node in sorted(line for line in lines if line.startswith("renderD")):
        gpu = await _check_amd(probe, GpuEntry(GpuVendor.AMD, node), lenient=True)
        if gpu is not None:
            found.append(gpu)
    return found


async def check_gpus(setting: GpuSetting, probe: ProbeRunner) -> list[GpuDevice]:
    """Check what `SANDBOX_RUNNER_GPUS` names and return the verified GPUs, or raise
    `GpuCheckError` with the reason. `none` runs no probe. `all` discovers NVIDIA and AMD (never
    Intel: that is listed only) and refuses when it finds nothing."""
    if not setting.enabled:
        return []
    verified: list[GpuDevice] = []
    if setting.discover_all:
        verified = [*await _discover_nvidia(probe), *await _discover_amd(probe)]
        if not verified:
            raise GpuCheckError(
                f"{ENV_SANDBOX_RUNNER_GPUS}=all found no GPU: no NVIDIA GPU through the NVIDIA "
                f"Container Toolkit, and no AMD GPU ({AMD_KFD_DEVICE} with a render node in "
                f"{AMD_RENDER_DIR}). Intel GPUs are offered only when listed: intel:renderD<N>. "
                f"Install the driver, or set {ENV_SANDBOX_RUNNER_GPUS}=none."
            )
        return verified
    for entry in setting.entries:
        if entry.vendor is GpuVendor.NVIDIA:
            verified.append(await _check_nvidia(probe, entry))
        elif entry.vendor is GpuVendor.INTEL:
            verified.append(await _check_intel(probe, entry))
        else:
            gpu = await _check_amd(probe, entry, lenient=False)
            assert gpu is not None
            verified.append(gpu)
    seen: dict[str, tuple[str, GpuDevice]] = {}
    for entry, gpu in zip(setting.entries, verified, strict=True):
        for key in (gpu.id, gpu.device_key):
            if not key:
                continue
            if key in seen:
                raise GpuCheckError(
                    f"{ENV_SANDBOX_RUNNER_GPUS}: {seen[key][0]} and {entry.token} are the same "
                    f"GPU ({gpu.id}); list it once."
                )
            seen[key] = (entry.token, gpu)
    return verified


# --- allocation ------------------------------------------------------------------------------


def vendors_for(request: EnvironmentGpu) -> tuple[GpuVendor, ...]:
    if request is EnvironmentGpu.NVIDIA:
        return (GpuVendor.NVIDIA,)
    if request is EnvironmentGpu.AMD:
        return (GpuVendor.AMD,)
    if request is EnvironmentGpu.INTEL:
        return (GpuVendor.INTEL,)
    return (GpuVendor.NVIDIA, GpuVendor.AMD, GpuVendor.INTEL)


def holders_from_containers(
    containers: Sequence[tuple[str, Mapping[str, str]]],
    gpus: Sequence[GpuDevice] = (),
) -> dict[str, GpuHolder]:
    """Which sandbox holds which GPU, from `(container id, labels)` of every CollHive container on
    the daemon (whoever's runner it is: a GPU is a physical thing). A label in an older spelling
    of a GPU's id (`nvidia:0`, from before ids were UUIDs) still counts as that GPU, so a sandbox
    that outlives the change keeps its GPU held."""
    canonical = {alias: gpu.id for gpu in gpus for alias in gpu.aliases}
    held: dict[str, GpuHolder] = {}
    for sandbox_id, labels in containers:
        gpu_id = labels.get(ENVIRONMENT_LABEL_GPU)
        gpu_id = canonical.get(gpu_id or "", gpu_id)
        if gpu_id:
            held[gpu_id] = GpuHolder(
                sandbox_id=sandbox_id,
                environment_id=labels.get(ENVIRONMENT_LABEL_ENVIRONMENT_ID, ""),
                session_id=labels.get(ENVIRONMENT_LABEL_SESSION_ID, ""),
            )
    return held


def pick_free_gpu(
    gpus: Sequence[GpuDevice], held: Mapping[str, GpuHolder], request: EnvironmentGpu
) -> GpuDevice | None:
    """The first GPU of a wanted vendor that nothing holds, in the order the host listed them."""
    vendors = vendors_for(request)
    for gpu in gpus:
        if gpu.vendor in vendors and gpu.id not in held:
            return gpu
    return None
