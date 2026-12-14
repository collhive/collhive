"""Egress proxy process entrypoint (egress).

Run as::

    python -m backend.egress_proxy

with `PROCESS_ROLE=egress-proxy`. Listens on `EGRESS_PROXY_BIND` (default
`0.0.0.0:3128`) and serves only the proxy: no database, no Docker, no HTTP
API, none of the backend's loops. Refuses to start (one CRITICAL line,
exit 1) on a role other than `egress-proxy` or a bad `EGRESS_PROXY_BIND`.
SIGTERM/SIGINT stop it: the listener closes, open tunnels are dropped.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path
from typing import NoReturn

# MUST run before any other backend.* import, as in backend/worker.py.
from backend.env import load_backend_env

load_backend_env()

from backend.telemetry.logging import configure_process_logging  # noqa: E402

configure_process_logging(Path(__file__).resolve().parent.parent / "logs")

from backend.egress_proxy.config import (  # noqa: E402
    EgressProxyConfigError,
    ProxyBind,
    resolve_egress_proxy_bind,
)
from backend.egress_proxy.proxy import EgressProxy  # noqa: E402
from backend.process_role import ProcessRoleConfigError, resolve_process_roles  # noqa: E402

logger = logging.getLogger("backend.egress_proxy")


def _refuse(message: str) -> NoReturn:
    logger.critical(message)
    logging.shutdown()
    os._exit(1)


def check_startup() -> ProxyBind:
    """Every boot refusal, in order; returns the listen address."""
    try:
        roles = resolve_process_roles()
    except ProcessRoleConfigError as exc:
        _refuse(str(exc))
    if not roles.runs_egress_proxy:
        _refuse(
            f"PROCESS_ROLE={roles.process_role!r} is not the egress proxy, but this process was "
            "started as one (python -m backend.egress_proxy). Set PROCESS_ROLE=egress-proxy, "
            "or use the entrypoint of the other role."
        )
    try:
        return resolve_egress_proxy_bind()
    except EgressProxyConfigError as exc:
        _refuse(str(exc))


async def serve(bind: ProxyBind) -> None:
    proxy = EgressProxy()
    server = await proxy.start(bind.host, bind.port)
    logger.info("Egress proxy listening on %s:%d", bind.host, bind.port)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    await stop.wait()
    server.close()
    # Drop open tunnels rather than wait for them (wait_closed waits for
    # every connection, and a tunnel may live for EGRESS_PROXY_MAX_TUNNEL_SECONDS).
    server.abort_clients()
    await server.wait_closed()
    await proxy.close()
    logger.info("Egress proxy stopped")


def main() -> None:
    asyncio.run(serve(check_startup()))


if __name__ == "__main__":
    main()
