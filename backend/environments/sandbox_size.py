"""The size of a sandbox: CPUs, memory and the ``/work`` space.

Pure arithmetic and wording - no I/O. A **runner** has a default and a maximum for each of the
three; an environment asks for any of them (NULL = the runner's default); a service asks for CPUs
(its memory is its own setting). CollHive resolves the effective size, checks it against the
runner's maximum and refuses - never clamps - a record that does not fit, naming the numbers.
``backend/services/sandbox_sizes.py`` is the database side.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple

from backend.constants import (
    DEFAULT_SANDBOX_CPUS,
    DEFAULT_SANDBOX_MEMORY_MIB,
    DEFAULT_SANDBOX_WORK_MIB,
    SANDBOX_CPUS_MAX,
    SANDBOX_CPUS_MIN,
    SANDBOX_MEMORY_MIB_MAX,
    SANDBOX_MEMORY_MIB_MIN,
    SANDBOX_PROGRAM_MEMORY_FLOOR_MIB,
    SANDBOX_TMP_MIB,
    SANDBOX_WORK_MIB_MAX,
    SANDBOX_WORK_MIB_MIN,
)
from backend.schemas.workspace_daemons import daemons_limits_refusal


class Refusal(NamedTuple):
    """Why a size does not fit: the refusal's ``code``, the ``field`` it is addressed to and a
    ``message`` naming the numbers."""

    code: str
    field: str
    message: str
    #: The runner whose limit refused (the link to its settings); None when no runner row exists
    #: (the in-process dev runner) or the refusal is not about a runner's maximum.
    runner_id: str | None = None


@dataclass(frozen=True)
class SandboxSize:
    cpus: int
    memory_mib: int
    work_mib: int


#: What every sandbox got before the sizes existed, and what an upgrade leaves every runner at.
TODAY = SandboxSize(DEFAULT_SANDBOX_CPUS, DEFAULT_SANDBOX_MEMORY_MIB, DEFAULT_SANDBOX_WORK_MIB)

SIZE_FIELDS = ("cpus", "memory_mib", "work_mib")


@dataclass(frozen=True)
class RunnerSizes:
    """A runner's sizes: what a record that asks for nothing gets, and the most it may ask for."""

    name: str
    default: SandboxSize
    maximum: SandboxSize
    runner_id: str | None = None


def implicit_sizes(name: str, largest_service_memory_mib: int = 0) -> RunnerSizes:
    """The in-process dev runner (no row): today's size by default; its maximum is today's too,
    except the memory, which is never below the largest service's already set (a service may ask
    for up to 16 GiB) - what the seed gives a runner row, so an upgrade refuses no saved
    service."""
    return RunnerSizes(
        name=name,
        default=TODAY,
        maximum=SandboxSize(
            TODAY.cpus, max(TODAY.memory_mib, largest_service_memory_mib), TODAY.work_mib
        ),
    )


def effective_size(
    defaults: SandboxSize,
    *,
    cpus: int | None = None,
    memory_mib: int | None = None,
    work_mib: int | None = None,
) -> SandboxSize:
    """What a record asking for *cpus* / *memory_mib* / *work_mib* (None: the default) gets."""
    return SandboxSize(
        cpus=defaults.cpus if cpus is None else cpus,
        memory_mib=defaults.memory_mib if memory_mib is None else memory_mib,
        work_mib=defaults.work_mib if work_mib is None else work_mib,
    )


# --- wording ---------------------------------------------------------------------------------


def cpus_text(cpus: int) -> str:
    return f"{cpus} CPU" if cpus == 1 else f"{cpus} CPUs"


def mib_text(mib: int) -> str:
    """``2048`` -> "2 GiB", ``1536`` -> "1.5 GiB", ``1000`` -> "1000 MiB"."""
    if mib >= 1024 and mib % 512 == 0:
        gib = mib / 1024
        return f"{gib:g} GiB"
    return f"{mib} MiB"


def _work_text(mib: int) -> str:
    return f"{mib_text(mib)} of work space"


# --- the arithmetic rules --------------------------------------------------------------------


def bounds_refusal(size: SandboxSize, *, field_prefix: str = "") -> tuple[str, str] | None:
    """``(field, message)`` when *size* is outside the absolute bounds, else None."""
    checks = (
        ("cpus", size.cpus, SANDBOX_CPUS_MIN, SANDBOX_CPUS_MAX, "CPUs", str),
        (
            "memory_mib",
            size.memory_mib,
            SANDBOX_MEMORY_MIB_MIN,
            SANDBOX_MEMORY_MIB_MAX,
            "The memory",
            mib_text,
        ),
        (
            "work_mib",
            size.work_mib,
            SANDBOX_WORK_MIB_MIN,
            SANDBOX_WORK_MIB_MAX,
            "The work space",
            mib_text,
        ),
    )
    for field, value, low, high, label, show in checks:
        if not low <= value <= high:
            what = "The CPUs" if label == "CPUs" else label
            return (
                f"{field_prefix}{field}",
                f"{what} must be between {show(low)} and {show(high)}, got {show(value)}.",
            )
    return None


def memory_rule_refusal(size: SandboxSize) -> str | None:
    """``/work`` and ``/tmp`` are memory-backed: the work space plus ``/tmp``'s space must leave at
    least ``SANDBOX_PROGRAM_MEMORY_FLOOR_MIB`` (768 MiB) of the memory for programs. Today's own
    size (2 GiB with a 1 GiB ``/work``) meets it exactly. Returns the refusal naming the numbers,
    else None."""
    needed = size.work_mib + SANDBOX_TMP_MIB
    if needed <= size.memory_mib - SANDBOX_PROGRAM_MEMORY_FLOOR_MIB:
        return None
    return (
        f"A work space of {mib_text(size.work_mib)} and {mib_text(SANDBOX_TMP_MIB)} of /tmp are "
        f"kept in memory, which would leave {mib_text(max(size.memory_mib - needed, 0))} of "
        f"{mib_text(size.memory_mib)} for programs; at least "
        f"{mib_text(SANDBOX_PROGRAM_MEMORY_FLOOR_MIB)} must be left. Raise the memory or lower "
        "the work space."
    )


def exceeds(
    size: SandboxSize, maximum: SandboxSize, *, check: tuple[str, ...] = SIZE_FIELDS
) -> list[str]:
    """The fields of *check* in which *size* is larger than *maximum*."""
    return [f for f in check if getattr(size, f) > getattr(maximum, f)]


#: What an admin does about a size refusal; the Studio Assistant and the API read it as text.
RAISE_MAXIMUM_ADVICE = (
    "Raise the runner's maximum in System → Sandbox runners, or choose a larger runner."
)


def _allowance(maximum: SandboxSize, over: list[str]) -> str:
    return _join([_amount(maximum, field) for field in over])


def _amount(size: SandboxSize, field: str) -> str:
    value = getattr(size, field)
    if field == "cpus":
        return cpus_text(value)
    if field == "memory_mib":
        return f"{mib_text(value)} of memory"
    return f"{mib_text(value)} of work space"


def _join(parts: list[str]) -> str:
    if len(parts) > 1:
        return ", ".join(parts[:-1]) + " and " + parts[-1]
    return parts[0]


def too_large_message(
    runner_name: str,
    record_name: str,
    size: SandboxSize,
    maximum: SandboxSize,
    over: list[str],
    *,
    advice: bool = True,
) -> str:
    """ "«Web search» asks for 2.5 GiB of memory; the «Default» sandbox runner allows at most
    2 GiB of memory per sandbox. Raise the runner's maximum in System → Sandbox runners, or choose
    a larger runner." Stands alone: the Studio Assistant and the API read it as it is."""
    text = (
        f"«{record_name}» asks for {_join([_amount(size, f) for f in over])}; the "
        f"«{runner_name}» sandbox runner allows at most {_allowance(maximum, over)} per sandbox."
    )
    return f"{text} {RAISE_MAXIMUM_ADVICE}" if advice else text


def daemons_refusal(
    record_name: str, size: SandboxSize, daemons: Iterable[Mapping[str, Any]] | None
) -> Refusal | None:
    """A workspace's daemons count inside its sandbox: they must leave at least
    ``WORKSPACE_DAEMONS_MIN_FREE_MEMORY_MIB`` of the memory and ``..._FREE_PROCESSES`` of the
    processes for its commands (``backend/schemas/workspace_daemons.py``)."""
    found = daemons_limits_refusal(daemons, memory_mib=size.memory_mib)
    if found is None:
        return None
    field, message = found
    return Refusal("daemons_too_large", field, f"«{record_name}»: {message}")


def fit_refusal(
    sizes: RunnerSizes,
    record_name: str,
    size: SandboxSize,
    *,
    check: tuple[str, ...] = SIZE_FIELDS,
    advice: bool = True,
    daemons: Iterable[Mapping[str, Any]] | None = None,
) -> Refusal | None:
    """Why a record of effective *size* does not fit on a runner: the first problem, else None.
    The maximum applies to every field of *check*; the memory rule (work space + /tmp leave
    768 MiB) to the effective size, whatever the record sets itself; a workspace's *daemons*
    (their stored JSON) must leave room for its commands inside that size."""
    over = exceeds(size, sizes.maximum, check=check)
    if over:
        return Refusal(
            "size_exceeds_runner",
            over[0],
            too_large_message(
                sizes.name,
                record_name,
                size,
                sizes.maximum,
                over,
                # The in-process dev runner has no settings page to raise anything on.
                advice=advice and sizes.runner_id is not None,
            ),
            sizes.runner_id,
        )
    if "work_mib" in check:
        message = memory_rule_refusal(size)
        if message is not None:
            return Refusal("work_space_too_large", "work_mib", f"«{record_name}»: {message}")
    return daemons_refusal(record_name, size, daemons)
