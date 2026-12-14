"""`all` mode's optional in-process sandbox runner.

For `make dev` only. With `ENVIRONMENTS_ENABLED=true` the backend's lifespan
also serves the runner's API on 127.0.0.1 only, at `SANDBOX_RUNNER_BIND`'s
port (plain HTTP, reached on loopback by the backend's own client —
`config.resolve_runner_url`); its host part is ignored, so the public dev
token is never reachable off the machine. Off by
default, so a laptop without Docker starts exactly as before, and refused
outside development (`config.embedded_runner_wanted`): there the runner is
its own service, the only one holding the Docker socket.

This module is the backend's ONE way into the runner's server side (an
import-linter contract allows `backend.main -> backend.sandbox_runner.embedded`
and nothing else), so it exposes only starting and stopping the embedded
server — nothing that drives Docker. When it is on but cannot start, the
backend still starts and logs one WARNING (Docker unreachable, or the port
taken).
"""

from __future__ import annotations

import asyncio
import logging

import uvicorn

from backend.process_role import ProcessRoles
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.config import embedded_runner_wanted, resolve_runner_settings
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.sandboxes import SandboxService
from backend.sandbox_runner.server import build_server

logger = logging.getLogger(__name__)

# Start and stop only: `backend.main` may import nothing else from here
# (backend/tests/unit/test_docker_access_only_in_sandbox_runner.py).
__all__ = ("EmbeddedRunner", "start_embedded_runner")


class EmbeddedRunner:
    """A handle on the running embedded server: it can only be stopped."""

    def __init__(self, server: uvicorn.Server, task: asyncio.Task) -> None:
        self._server = server
        self._task = task

    def request_stop(self) -> asyncio.Task:
        """Ask the server to exit; the caller awaits the returned task, bounded
        (`backend/main.py`'s lifespan waits on it with the loops)."""
        self._server.should_exit = True
        return self._task


async def _serve(server: uvicorn.Server) -> None:
    try:
        await server.serve()
    except SystemExit:
        # uvicorn calls sys.exit() when it cannot bind or its app's startup
        # fails; inside a task that would end the whole backend.
        logger.warning(
            "in-process sandbox runner failed to start (see the uvicorn error above); "
            "the backend keeps running without it"
        )


async def start_embedded_runner(roles: ProcessRoles) -> EmbeddedRunner | None:
    """Start the in-process runner when this process should run one.

    Returns None (starting nothing) unless `all` mode has
    `ENVIRONMENTS_ENABLED=true` AND Docker answers a ping. Configuration
    errors were already refused at boot by `check_backend_runner_config`.
    """
    if not embedded_runner_wanted(roles):
        return None
    settings = resolve_runner_settings(embedded=True)
    docker = DockerHandle(settings.docker_host)
    if not await docker.reachable():
        await docker.aclose()
        logger.warning(
            "ENVIRONMENTS_ENABLED=true but Docker is not reachable — the in-process "
            "sandbox runner is not started (execution environments are unavailable)"
        )
        return None
    service = SandboxService(
        docker,
        runtime=settings.runtime,
        max_output_bytes=settings.exec_max_output_bytes,
        egress=settings.egress,
        runner_id=settings.runner_id,
        gpu_setting=settings.gpus,
    )
    app = create_runner_app(token=settings.token, service=service)
    server = build_server(app, settings.bind, tls=None, embedded=True)
    task = asyncio.create_task(_serve(server), name="embedded_sandbox_runner")
    logger.info(
        "in-process sandbox runner starting on %s:%d", settings.bind.host, settings.bind.port
    )
    return EmbeddedRunner(server=server, task=task)
