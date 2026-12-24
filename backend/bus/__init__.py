"""The live bus: the one interface through
which processes of a deployment reach each other in real time.

``get_bus()`` is the process's bus. The lifespan of a process that runs chat
installs the configured backend (``start_bus``); a process that did not (a test,
a script) falls back to an in-process bus, so there is always exactly one
delivery path. Nothing outside this package spells ``pg_notify``, ``LISTEN`` or
imports ``asyncpg`` (import-linter contract, ``test_no_bare_bus_access``).
"""

from __future__ import annotations

import asyncio

from backend.bus.channels import conv_channel, queue_channel, user_channel
from backend.bus.protocol import (
    Bus,
    BusBackend,
    BusConfigError,
    BusError,
    BusPayloadTooLargeError,
    Callback,
    GapListener,
    resolve_bus_backend,
)
from backend.constants import ENV_ENVIRONMENT, env_str

_bus: Bus | None = None
# The in-process fallback is tied to the event loop it was first used on (its
# dispatcher task lives there): a different loop (the next test, a re-run of the
# application in one process) gets a fresh one.
_fallback_loop: asyncio.AbstractEventLoop | None = None


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


# Environments where a process may run on the in-process fallback (no bus
# started): development, tests, scripts. Anywhere else a missing bus is a bug -
# the silent fallback would make every frame invisible to the other processes.
_FALLBACK_ENVIRONMENTS = ("", "development", "dev", "test")


def get_bus() -> Bus:
    """The process's bus. An in-process one stands in when none was started - in
    development and tests only; elsewhere that is a ``BusError``."""
    global _bus, _fallback_loop
    if _bus is None or (_fallback_loop is not None and _fallback_loop is not _running_loop()):
        environment = env_str(ENV_ENVIRONMENT, "").lower()
        if environment not in _FALLBACK_ENVIRONMENTS:
            raise BusError(
                f"no bus was started in this {environment!r} process (start_bus); the "
                "in-process fallback is for development and tests only"
            )
        from backend.bus.memory import MemoryBus

        _bus = MemoryBus()
        _fallback_loop = _running_loop()
    return _bus


def set_bus(bus: Bus | None) -> None:
    """Replace the process's bus (tests; ``None`` resets it)."""
    global _bus, _fallback_loop
    _bus = bus
    _fallback_loop = None


def bus_installed() -> bool:
    return _bus is not None


async def start_bus(application_name: str | None = None) -> Bus:
    """Build, start and install the configured backend (the lifespan, after the
    database is known to be reachable). Raises ``BusConfigError`` for an
    unknown ``BUS_BACKEND`` (*application_name* names the LISTEN
    connection in ``pg_stat_activity``) - call ``resolve_bus_backend()`` first to refuse
    boot cleanly."""
    backend = resolve_bus_backend()
    if backend == BusBackend.POSTGRES:
        from backend.bus.postgres import PostgresBus

        bus: Bus = PostgresBus(application_name=application_name)
    else:  # pragma: no cover - the enum is closed
        raise BusConfigError(f"no bus backend {backend!r}")
    await bus.start()
    set_bus(bus)
    return bus


def start_send_only_bus(application_name: str | None = None) -> Bus:
    """Install a bus that only SENDS: no LISTEN connection, no ``start()``. For a
    process that runs no chat but still tells users' sockets something (a worker's
    scheduler or housekeeping announcing an automation run): a notification is one
    autocommit ``pg_notify`` on a pooled connection, taken and returned at once.
    Nothing is received here, so ``connected`` stays False and the frame layer
    serves only this process's own (none) sockets directly."""
    backend = resolve_bus_backend()
    if backend == BusBackend.POSTGRES:
        from backend.bus.postgres import PostgresBus

        bus: Bus = PostgresBus(application_name=application_name)
    else:  # pragma: no cover - the enum is closed
        raise BusConfigError(f"no bus backend {backend!r}")
    set_bus(bus)
    return bus


async def stop_bus() -> None:
    global _bus, _fallback_loop
    bus, _bus = _bus, None
    _fallback_loop = None
    if bus is not None:
        await bus.stop()


__all__ = [
    "Bus",
    "BusBackend",
    "BusConfigError",
    "BusError",
    "BusPayloadTooLargeError",
    "Callback",
    "GapListener",
    "bus_installed",
    "conv_channel",
    "get_bus",
    "queue_channel",
    "resolve_bus_backend",
    "set_bus",
    "start_bus",
    "start_send_only_bus",
    "stop_bus",
    "user_channel",
]
