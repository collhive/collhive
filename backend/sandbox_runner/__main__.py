"""Dedicated sandbox runner process entrypoint.

Run as::

    python -m backend.sandbox_runner

with `PROCESS_ROLE=sandbox-runner`. Serves only the runner's API on
`SANDBOX_RUNNER_BIND` — plain HTTP on the internal network, or TLS when
`SANDBOX_RUNNER_TLS_CERT`/`_KEY` are set: no public routes, no database,
none of the web backend's loops, and it never imports `backend.main` or
`backend.worker`. Refuses to start (one CRITICAL line, exit 1) on a role
other than `sandbox-runner`, a missing or dev-default
`SANDBOX_RUNNER_TOKEN` in production, a bad `SANDBOX_RUNNER_BIND`, a
half-configured or unreadable TLS pair, an `ENVIRONMENT_RUNTIME` other than
runc/runsc, or a bad `ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES`. An unreachable
Docker does not stop it: `/healthz` then reports `degraded`, and the lease
sweep retries every interval. Signals are uvicorn's own (SIGTERM/SIGINT
stop it).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import NoReturn

# MUST run before any other backend.* import, as in backend/worker.py.
from backend.env import load_backend_env

load_backend_env()

from backend.telemetry.logging import configure_process_logging  # noqa: E402

configure_process_logging(Path(__file__).resolve().parent.parent / "logs")

from backend.process_role import ProcessRoleConfigError, resolve_process_roles  # noqa: E402
from backend.sandbox_runner.app import create_runner_app  # noqa: E402
from backend.sandbox_runner.config import (  # noqa: E402
    RunnerSettings,
    SandboxRunnerConfigError,
    resolve_runner_settings,
)
from backend.sandbox_runner.docker_backend import DockerHandle  # noqa: E402
from backend.sandbox_runner.sandboxes import SandboxService  # noqa: E402
from backend.sandbox_runner.server import build_server  # noqa: E402

logger = logging.getLogger("backend.sandbox_runner")


def _refuse(message: str) -> NoReturn:
    logger.critical(message)
    logging.shutdown()
    os._exit(1)


def check_startup() -> RunnerSettings:
    """Every boot refusal, in order; returns the settings when all pass."""
    try:
        roles = resolve_process_roles()
    except ProcessRoleConfigError as exc:
        _refuse(str(exc))
    if not roles.runs_sandbox_runner:
        _refuse(
            f"PROCESS_ROLE={roles.process_role!r} is not the sandbox runner, but this process "
            "was started as one (python -m backend.sandbox_runner). Set "
            "PROCESS_ROLE=sandbox-runner, or use `uvicorn backend.main:app` / "
            "`python -m backend.worker` for the other roles."
        )
    try:
        return resolve_runner_settings(embedded=False)
    except SandboxRunnerConfigError as exc:
        _refuse(str(exc))


def main() -> None:
    settings = check_startup()
    logger.info(
        "Sandbox runner starting on %s:%d (%s; runtime %s; exec output cap %d bytes)",
        settings.bind.host,
        settings.bind.port,
        "TLS" if settings.tls else "plain HTTP, internal network",
        settings.runtime,
        settings.exec_max_output_bytes,
    )
    service = SandboxService(
        DockerHandle(settings.docker_host),
        runtime=settings.runtime,
        max_output_bytes=settings.exec_max_output_bytes,
        egress=settings.egress,
        runner_id=settings.runner_id,
        gpu_setting=settings.gpus,
    )
    app = create_runner_app(token=settings.token, service=service)
    server = build_server(app, settings.bind, tls=settings.tls, embedded=False)
    # uvicorn handles SIGTERM/SIGINT: a graceful shutdown, then the signal is
    # re-raised under its default handler, so the process ends by it.
    server.run()


if __name__ == "__main__":
    main()
