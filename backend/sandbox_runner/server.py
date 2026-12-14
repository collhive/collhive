"""Serving the sandbox runner's app with uvicorn.

Used by both the dedicated process (`backend/sandbox_runner/__main__.py`,
plain HTTP on the internal network or TLS when remote) and `all` mode's
in-process dev runner (`backend/sandbox_runner/embedded.py`, loopback HTTP).
`log_config=None` keeps uvicorn from reconfiguring logging, so its lines go
through the process's own JSON handlers; access logs are off (the runner is
called once per tool call, and the backend audits those).
"""

from __future__ import annotations

import contextlib

import uvicorn
from fastapi import FastAPI

from backend.sandbox_runner.config import BindAddress, ServerTls


class EmbeddedServer(uvicorn.Server):
    """A uvicorn server that leaves signal handling to its host process.

    `uvicorn.Server.serve()` installs SIGINT/SIGTERM handlers on the main
    thread; inside `all` mode's lifespan that would take them from the
    public server, so this one never installs any and is stopped through
    `should_exit` by the lifespan instead.
    """

    def capture_signals(self):  # type: ignore[override]
        return contextlib.nullcontext()


def build_server(
    app: FastAPI, bind: BindAddress, *, tls: ServerTls | None, embedded: bool
) -> uvicorn.Server:
    config = uvicorn.Config(
        app,
        host=bind.host,
        port=bind.port,
        log_config=None,
        access_log=False,
        lifespan="on",
        ssl_certfile=tls.cert_file if tls else None,
        ssl_keyfile=tls.key_file if tls else None,
    )
    return EmbeddedServer(config) if embedded else uvicorn.Server(config)
