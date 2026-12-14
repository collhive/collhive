"""This process's identity: computed once, at import."""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from backend.constants import (
    BUS_LISTEN_APPLICATION_NAME_SUFFIX,
    POSTGRES_APPLICATION_NAME_MAX_BYTES,
)
from backend.process_role import ProcessRoleConfigError, resolve_process_roles

UNKNOWN_ROLE = "unknown"


@dataclass(frozen=True)
class ProcessIdentity:
    process_id: UUID
    role: str
    host: str
    pid: int
    started_at: datetime

    @property
    def label(self) -> str:
        """``host:pid`` - what the dashboard shows for a process."""
        return f"{self.host}:{self.pid}"

    @property
    def application_name(self) -> str:
        """``collhive-<role>-<host>-<pid>``, short enough that the bus's LISTEN
        connection can add ``:listen`` and still fit Postgres's 63 bytes."""
        return build_application_name(self.role, self.host, self.pid)

    @property
    def listen_application_name(self) -> str:
        return self.application_name + BUS_LISTEN_APPLICATION_NAME_SUFFIX


def _truncate_bytes(text: str, limit: int) -> str:
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def build_application_name(role: str, host: str, pid: int) -> str:
    """The name for one process's connections. The host is cut to fit, never
    the role or the pid; the whole name leaves room for the ``:listen`` suffix."""
    budget = POSTGRES_APPLICATION_NAME_MAX_BYTES - len(BUS_LISTEN_APPLICATION_NAME_SUFFIX)
    safe_host = "".join(c if c.isascii() and (c.isalnum() or c in "-_.") else "-" for c in host)
    prefix = f"collhive-{role}-"
    suffix = f"-{pid}"
    room = max(budget - len(prefix) - len(suffix), 0)
    return f"{prefix}{_truncate_bytes(safe_host, room)}{suffix}"


def _resolve_role() -> str:
    try:
        return resolve_process_roles().process_role
    except ProcessRoleConfigError:
        # The entrypoint reports a bad PROCESS_ROLE properly and exits; this
        # module is imported early and must not be the first place it surfaces.
        return UNKNOWN_ROLE


IDENTITY = ProcessIdentity(
    process_id=uuid4(),
    role=_resolve_role(),
    host=socket.gethostname(),
    pid=os.getpid(),
    started_at=datetime.now(UTC),
)
