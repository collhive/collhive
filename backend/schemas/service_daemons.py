"""A service's daemons: long-running processes its container keeps up between calls.

The shape a definition declares (``daemons`` in ``definition.yaml``), the shape the service record
stores (``services.daemons``, JSONB, the model's own JSON) and the shape the admin API echoes.
Context API 3 (``SERVICE_DAEMONS_MIN_CONTEXT_API``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from backend.constants import (
    DEFAULT_SERVICE_DAEMON_MAX_PROCESSES,
    DEFAULT_SERVICE_DAEMON_MEMORY_MIB,
    SERVICE_DAEMON_ARGV_MAX_TOKENS,
    SERVICE_DAEMON_ARGV_TOKEN_MAX_CHARS,
    SERVICE_DAEMON_ENV_MAX,
    SERVICE_DAEMON_ENV_NAME_PATTERN,
    SERVICE_DAEMON_ENV_VALUE_MAX_CHARS,
    SERVICE_DAEMON_MAX_PROCESSES_MAX,
    SERVICE_DAEMON_MAX_PROCESSES_MIN,
    SERVICE_DAEMON_MEMORY_MIB_MAX,
    SERVICE_DAEMON_MEMORY_MIB_MIN,
    SERVICE_DAEMON_NAME_PATTERN,
    SERVICE_DAEMON_READY_TIMEOUT_DEFAULT_SECONDS,
    SERVICE_DAEMON_READY_TIMEOUT_MAX_SECONDS,
    SERVICE_DAEMON_READY_TIMEOUT_MIN_SECONDS,
    SERVICE_DAEMONS_MAX,
)

DaemonArgv = Annotated[
    list[
        Annotated[
            str,
            StringConstraints(min_length=1, max_length=SERVICE_DAEMON_ARGV_TOKEN_MAX_CHARS),
        ]
    ],
    Field(min_length=1, max_length=SERVICE_DAEMON_ARGV_MAX_TOKENS),
]


class ServiceDaemonReady(BaseModel):
    """How the runner knows a daemon is up: a local port that accepts connections, or a command
    that exits 0. Exactly one of the two."""

    model_config = ConfigDict(extra="forbid")

    port: int | None = Field(
        default=None,
        ge=1,
        le=65535,
        description="A port on 127.0.0.1 that must accept a connection.",
    )
    command: DaemonArgv | None = Field(
        default=None, description="A command (argv) that must exit 0."
    )
    timeout_seconds: int = Field(
        default=SERVICE_DAEMON_READY_TIMEOUT_DEFAULT_SECONDS,
        ge=SERVICE_DAEMON_READY_TIMEOUT_MIN_SECONDS,
        le=SERVICE_DAEMON_READY_TIMEOUT_MAX_SECONDS,
        description="How long the first call waits for the daemon to be ready.",
    )

    @model_validator(mode="after")
    def _exactly_one_check(self) -> ServiceDaemonReady:
        if (self.port is None) == (self.command is None):
            raise ValueError("ready needs exactly one of port or command")
        return self


class ServiceDaemonDefinition(BaseModel):
    """One daemon: started with the service's container, as its own user, outside the calls'
    pool. It is shared by every employee's calls."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=SERVICE_DAEMON_NAME_PATTERN, description="Unique within the service.")
    command: DaemonArgv = Field(description="The command to run, as an argv list.")
    ready: ServiceDaemonReady | None = Field(
        default=None,
        description="Absent: the daemon counts as ready once started.",
    )
    restart: Literal["on_failure", "never"] = "on_failure"
    memory_mib: int = Field(
        default=DEFAULT_SERVICE_DAEMON_MEMORY_MIB,
        ge=SERVICE_DAEMON_MEMORY_MIB_MIN,
        le=SERVICE_DAEMON_MEMORY_MIB_MAX,
        description="Added on top of the container's memory.",
    )
    max_processes: int = Field(
        default=DEFAULT_SERVICE_DAEMON_MAX_PROCESSES,
        ge=SERVICE_DAEMON_MAX_PROCESSES_MIN,
        le=SERVICE_DAEMON_MAX_PROCESSES_MAX,
        description="Added on top of the container's process limit.",
    )
    env: dict[str, str] | None = Field(
        default=None, description="Environment variables: plain values, never a secret."
    )

    @field_validator("env")
    @classmethod
    def _check_env(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        if v is None:
            return v
        if len(v) > SERVICE_DAEMON_ENV_MAX:
            raise ValueError(f"at most {SERVICE_DAEMON_ENV_MAX} variables")
        for key, value in v.items():
            if not re.fullmatch(SERVICE_DAEMON_ENV_NAME_PATTERN, key):
                raise ValueError(f"{key!r} is not a valid variable name")
            if len(value) > SERVICE_DAEMON_ENV_VALUE_MAX_CHARS:
                raise ValueError(f"the value of {key} is too long")
        return v


def _names_unique(daemons: list[ServiceDaemonDefinition]) -> list[ServiceDaemonDefinition]:
    names = [d.name for d in daemons]
    if len(set(names)) != len(names):
        raise ValueError("daemon names must be unique")
    return daemons


#: 1 to ``SERVICE_DAEMONS_MAX`` daemons with distinct names.
DaemonList = Annotated[
    list[ServiceDaemonDefinition],
    Field(min_length=1, max_length=SERVICE_DAEMONS_MAX),
    AfterValidator(_names_unique),
]


def daemons_json(daemons: list[ServiceDaemonDefinition] | None) -> list[dict[str, object]] | None:
    """The stored / hashed form: the models' JSON, None where there are none."""
    if not daemons:
        return None
    return [d.model_dump(mode="json", exclude_none=True) for d in daemons]


def daemons_memory_mib(
    daemons: Iterable[ServiceDaemonDefinition | Mapping[str, Any]] | None,
) -> int:
    """The memory the daemons add on top of the container's own (what the runner checks a
    container's size against, with the service's `memory_mib`). Takes the models or their stored
    JSON."""
    total = 0
    for daemon in daemons or ():
        value = daemon.get("memory_mib") if isinstance(daemon, Mapping) else daemon.memory_mib
        total += value if isinstance(value, int) else DEFAULT_SERVICE_DAEMON_MEMORY_MIB
    return total
