"""A workspace's daemons: long-running processes CollHive starts with an environment session,
keeps up between tool calls and stops with the session.

The fields, the validation and the stored form are a service's daemons (`service_daemons`): a
workspace's differ only in what they mean. They live inside the sandbox of ONE session (never
shared between sessions), so their ``memory_mib`` and ``max_processes`` are counted INSIDE the
sandbox's own limits, not added on top of them. Needs ``definition_schema`` 4
(``WORKSPACE_DAEMONS_MIN_DEFINITION_SCHEMA``).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Annotated, Any

from pydantic import AfterValidator, Field, model_validator

from backend.constants import (
    DEFAULT_SERVICE_DAEMON_MAX_PROCESSES,
    DEFAULT_SERVICE_DAEMON_MEMORY_MIB,
    ENVIRONMENT_CONTAINER_PIDS_LIMIT,
    SERVICE_DAEMON_MAX_PROCESSES_MAX,
    SERVICE_DAEMON_MAX_PROCESSES_MIN,
    SERVICE_DAEMON_MEMORY_MIB_MAX,
    SERVICE_DAEMON_MEMORY_MIB_MIN,
    SERVICE_DAEMON_NAME_PATTERN,
    SERVICE_DAEMONS_MAX,
    WORKSPACE_DAEMON_MAX_JSON_BYTES,
    WORKSPACE_DAEMONS_MIN_FREE_MEMORY_MIB,
    WORKSPACE_DAEMONS_MIN_FREE_PROCESSES,
)
from backend.schemas.service_daemons import ServiceDaemonDefinition, _names_unique, daemons_json


class WorkspaceDaemonDefinition(ServiceDaemonDefinition):
    """One daemon of a workspace: started with the session's sandbox as its own user (never the
    sandbox user), supervised, restarted when it exits, and restarted on purpose when the
    employee stops a running command."""

    name: str = Field(
        pattern=SERVICE_DAEMON_NAME_PATTERN, description="Unique within the workspace."
    )
    memory_mib: int = Field(
        default=DEFAULT_SERVICE_DAEMON_MEMORY_MIB,
        ge=SERVICE_DAEMON_MEMORY_MIB_MIN,
        le=SERVICE_DAEMON_MEMORY_MIB_MAX,
        description="Counted inside the sandbox's memory.",
    )
    max_processes: int = Field(
        default=DEFAULT_SERVICE_DAEMON_MAX_PROCESSES,
        ge=SERVICE_DAEMON_MAX_PROCESSES_MIN,
        le=SERVICE_DAEMON_MAX_PROCESSES_MAX,
        description="Counted inside the sandbox's process limit.",
    )

    @model_validator(mode="after")
    def _small_enough_for_a_label(self) -> WorkspaceDaemonDefinition:
        # The sandbox keeps the definition in a container label (a restarted runner starts the
        # daemons again from it).
        size = len(
            json.dumps(self.model_dump(mode="json", exclude_none=True), separators=(",", ":"))
        )
        if size > WORKSPACE_DAEMON_MAX_JSON_BYTES:
            raise ValueError(
                f"a daemon's definition is at most {WORKSPACE_DAEMON_MAX_JSON_BYTES} bytes "
                f"(this one is {size})"
            )
        return self


#: 1 to ``SERVICE_DAEMONS_MAX`` daemons with distinct names.
WorkspaceDaemonList = Annotated[
    list[WorkspaceDaemonDefinition],
    Field(min_length=1, max_length=SERVICE_DAEMONS_MAX),
    AfterValidator(_names_unique),
]

#: What a create or an edit sends: 0 (none) to ``SERVICE_DAEMONS_MAX`` daemons, distinct names.
WorkspaceDaemonsBody = Annotated[
    list[WorkspaceDaemonDefinition],
    Field(max_length=SERVICE_DAEMONS_MAX),
    AfterValidator(_names_unique),
]

__all__ = [
    "WorkspaceDaemonDefinition",
    "WorkspaceDaemonList",
    "WorkspaceDaemonsBody",
    "daemons_json",
    "daemons_limits_refusal",
    "daemons_processes",
]


def _field_of(daemon: ServiceDaemonDefinition | Mapping[str, Any], name: str, default: int) -> int:
    value = daemon.get(name) if isinstance(daemon, Mapping) else getattr(daemon, name)
    return value if isinstance(value, int) else default


def daemons_processes(
    daemons: Iterable[ServiceDaemonDefinition | Mapping[str, Any]] | None,
) -> int:
    """The processes the daemons may hold in all (their ``max_processes`` added). Takes the
    models or their stored JSON."""
    return sum(
        _field_of(d, "max_processes", DEFAULT_SERVICE_DAEMON_MAX_PROCESSES) for d in daemons or ()
    )


def daemons_memory(
    daemons: Iterable[ServiceDaemonDefinition | Mapping[str, Any]] | None,
) -> int:
    """The memory (MiB) the daemons may hold in all (their ``memory_mib`` added)."""
    return sum(_field_of(d, "memory_mib", DEFAULT_SERVICE_DAEMON_MEMORY_MIB) for d in daemons or ())


def daemons_limits_refusal(
    daemons: Iterable[ServiceDaemonDefinition | Mapping[str, Any]] | None,
    *,
    memory_mib: int,
    processes: int = ENVIRONMENT_CONTAINER_PIDS_LIMIT,
) -> tuple[str, str] | None:
    """``(field, message)`` when the daemons leave too little of the sandbox's *memory_mib* or
    *processes* for its commands (the minimums are the ``WORKSPACE_DAEMONS_MIN_FREE_*``
    constants), else None. The field names what to lower: ``daemons.memory_mib`` or
    ``daemons.max_processes`` (the message says which, and the numbers)."""
    listed = list(daemons or ())
    if not listed:
        return None
    memory = daemons_memory(listed)
    if memory_mib - memory < WORKSPACE_DAEMONS_MIN_FREE_MEMORY_MIB:
        return (
            "daemons.memory_mib",
            f"The daemons' memory_mib adds up to {memory} MiB, which leaves "
            f"{max(memory_mib - memory, 0)} MiB of the sandbox's {memory_mib} MiB for its "
            f"commands; at least {WORKSPACE_DAEMONS_MIN_FREE_MEMORY_MIB} MiB must be left. Lower "
            "the daemons' memory_mib or raise the workspace's memory.",
        )
    count = daemons_processes(listed)
    if processes - count < WORKSPACE_DAEMONS_MIN_FREE_PROCESSES:
        return (
            "daemons.max_processes",
            f"The daemons' max_processes adds up to {count}, which leaves "
            f"{max(processes - count, 0)} of the sandbox's {processes} processes for its "
            f"commands; at least {WORKSPACE_DAEMONS_MIN_FREE_PROCESSES} must be left. Lower the "
            "daemons' max_processes.",
        )
    return None
