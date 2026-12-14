"""The GPU an environment asks for, judged against a runner.

Pure wording and matching - no I/O. An environment asks for ``none`` (default), ``any`` (whichever
GPU is free) or one vendor. It is allowed only on a runner that is **dedicated** to GPU sandboxes
and whose last health check **reported** a matching GPU. ``backend/services/sandbox_gpus.py`` is
the database side; the refusals name the reason ("«Render box» is not dedicated to GPU
sandboxes", "«Render box» reports no NVIDIA GPU").
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from backend.constants import GPU_VENDOR_LABELS, EnvironmentGpu, GpuVendor
from backend.environments.sandbox_size import Refusal

NOT_DEDICATED_CODE = "runner_not_dedicated"
NO_GPU_CODE = "runner_has_no_gpu"

DEDICATED_WARNING = (
    "Runs GPU sandboxes: a sandbox escape through the GPU driver lands on this host. "
    "Keep nothing else on it."
)

_VENDOR_LABEL = {GpuVendor(k): v for k, v in GPU_VENDOR_LABELS.items()}


_VENDOR_ASKS = (EnvironmentGpu.NVIDIA, EnvironmentGpu.AMD, EnvironmentGpu.INTEL)


@dataclass(frozen=True)
class RunnerGpus:
    """What a runner offers for GPU sandboxes: its name, whether it is dedicated, and the GPUs its
    last good health check reported (``{id, vendor, model, memory_mib, held_by}`` each)."""

    name: str
    dedicated: bool
    gpus: tuple[Mapping[str, Any], ...] = ()


def vendors_wanted(gpu: str) -> tuple[str, ...]:
    """The vendors an environment's ``gpu`` accepts."""
    if gpu == EnvironmentGpu.NVIDIA:
        return (GpuVendor.NVIDIA.value,)
    if gpu == EnvironmentGpu.AMD:
        return (GpuVendor.AMD.value,)
    if gpu == EnvironmentGpu.INTEL:
        return (GpuVendor.INTEL.value,)
    return (GpuVendor.NVIDIA.value, GpuVendor.AMD.value, GpuVendor.INTEL.value)


def matching(runner: RunnerGpus, gpu: str) -> list[Mapping[str, Any]]:
    """The runner's reported GPUs an environment asking for *gpu* could take."""
    wanted = vendors_wanted(gpu)
    return [g for g in runner.gpus if g.get("vendor") in wanted]


def kind_text(gpu: str) -> str:
    """ "GPU", "NVIDIA GPU", "AMD GPU" or "Intel GPU"."""
    if gpu in _VENDOR_ASKS:
        return f"{_VENDOR_LABEL[GpuVendor(gpu)]} GPU"
    return "GPU"


def gpu_refusal(runner: RunnerGpus, gpu: str, *, judge_report: bool = True) -> Refusal | None:
    """Why an environment asking for *gpu* cannot run on *runner*, or None when it can (always,
    for ``none``). Dedicated first: a runner that is not set aside for GPU sandboxes never gets
    one, whatever it reports. *judge_report* False skips the "reports a matching GPU" half (a
    runner just added has no report yet)."""
    if gpu == EnvironmentGpu.NONE:
        return None
    if not runner.dedicated:
        return Refusal(
            NOT_DEDICATED_CODE,
            "gpu",
            f"«{runner.name}» is not dedicated to GPU sandboxes. Mark it dedicated on the "
            "Sandbox runners page, or choose another runner.",
        )
    if judge_report and not matching(runner, gpu):
        return Refusal(
            NO_GPU_CODE,
            "gpu",
            f"«{runner.name}» reports no {kind_text(gpu)}. Check the runner to refresh what it "
            "reports, or choose another runner.",
        )
    return None


def gpu_label(gpu: Mapping[str, Any]) -> str:
    """ "NVIDIA L4 · 24 GiB" as a GPU is shown."""
    vendor = _VENDOR_LABEL.get(GpuVendor(gpu["vendor"]), str(gpu["vendor"]))
    model = str(gpu.get("model") or "").strip()
    text = model if model.upper().startswith(vendor.upper()) else f"{vendor} {model}".strip()
    memory = gpu.get("memory_mib")
    if isinstance(memory, int) and memory > 0:
        gib = memory / 1024
        text += f" · {gib:g} GiB" if gib == int(gib) else f" · {gib:.1f} GiB"
    return text


def total_text(gpus: Iterable[Mapping[str, Any]]) -> str:
    """ "2 GPUs" / "1 GPU" for a runner's list."""
    count = len(list(gpus))
    return f"{count} GPU{'' if count == 1 else 's'}"


def gpu_ask_text(gpu: str) -> str:
    """How a definition's ask reads: "a GPU" for any, "a GPU (NVIDIA)", "a GPU (Intel)"..."""
    if gpu in _VENDOR_ASKS:
        return f"a GPU ({_VENDOR_LABEL[GpuVendor(gpu)]})"
    return "a GPU"
