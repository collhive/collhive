# ruff: noqa: F811
"""Two REAL sandbox runners on this host.

Two `python -m backend.sandbox_runner` processes with distinct ports and `SANDBOX_RUNNER_ID`s
(both on this machine's one Docker daemon, which is why every sandbox is labelled with its
runner's id), each a `sandbox_runners` row. The backend side is real HTTP to those ports through
the real client: routing, the move and its clean-up on the old runner, fail closed when a runner
stops, and a runner that serves TLS with a private CA. Not covered here (not feasible on one
host): the egress proxies of two Docker daemons (each runner has its own proxy in production) and
two machines.

Skips cleanly with no Docker daemon or no base image (the module's own check)."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import aiodocker
import backend.services.execution_environments as svc
import pytest
from backend import orchestrator
from backend.constants import ENVIRONMENT_LABEL_ENVIRONMENT_ID, ENVIRONMENT_LABEL_RUNNER_ID
from backend.environments import dispatch
from backend.environments.context import SessionOwner, session_owner
from backend.schemas.execution_environments import (
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.schemas.sandbox_runners import SandboxRunnerCreate, SandboxRunnerPatch
from backend.services import sandbox_runners
from backend.tests.fixtures.environment_sessions import make_conversation
from backend.tests.fixtures.self_signed_tls import write_self_signed_pair
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_environment_jobs_docker import (  # noqa: F401 - fixtures
    cleanup,
    db,
    docker,
)
from backend.tests.integration.test_user_personas_service import make_user
from pydantic_ai import ModelRetry

_REPO_ROOT = Path(__file__).resolve().parents[4]
TOKEN = "two-real-runners-token"
_SCRUBBED = (
    "ENVIRONMENT",
    "SANDBOX_RUNNER_TOKEN",
    "SANDBOX_RUNNER_BIND",
    "SANDBOX_RUNNER_URL",
    "SANDBOX_RUNNER_TLS_CERT",
    "SANDBOX_RUNNER_TLS_KEY",
    "SANDBOX_RUNNER_TLS_CA",
    "SANDBOX_RUNNER_ID",
    "ENVIRONMENTS_ENABLED",
    "PROCESS_ROLE",
    "WORKER_ROLES",
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class RealRunner:
    def __init__(self, runner_id: str, port: int, process: subprocess.Popen, scheme="http"):
        self.runner_id, self.port, self.process, self.scheme = runner_id, port, process, scheme

    @property
    def url(self) -> str:
        host = "localhost" if self.scheme == "https" else "127.0.0.1"
        return f"{self.scheme}://{host}:{self.port}"

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()


@contextmanager
def real_runner(tmp_path: Path, **overrides: str):
    port = _free_port()
    runner_id = f"t{uuid.uuid4().hex[:8]}"
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED}
    env.update(
        LOG_DIR=str(tmp_path / f"logs-{runner_id}"),
        PROCESS_ROLE="sandbox-runner",
        ENVIRONMENT="production",
        SANDBOX_RUNNER_TOKEN=TOKEN,
        SANDBOX_RUNNER_BIND=f"127.0.0.1:{port}",
        SANDBOX_RUNNER_ID=runner_id,
        **overrides,
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "backend.sandbox_runner"],
        cwd=_REPO_ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    runner = RealRunner(
        runner_id, port, process, "https" if "SANDBOX_RUNNER_TLS_CERT" in overrides else "http"
    )
    try:
        deadline = time.monotonic() + 40
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                assert process.poll() is None, process.communicate()[1]
                assert time.monotonic() < deadline, "the runner never started listening"
                time.sleep(0.2)
        yield runner
    finally:
        runner.stop()


async def _containers(client: aiodocker.Docker, environment_id, runner: RealRunner) -> list:
    return await client.containers.list(
        all=True,
        filters={
            "label": [
                f"{ENVIRONMENT_LABEL_ENVIRONMENT_ID}={environment_id}",
                f"{ENVIRONMENT_LABEL_RUNNER_ID}={runner.runner_id}",
            ]
        },
    )


async def _exec(env, user, conversation, command="echo from-the-box"):
    with session_owner(SessionOwner(conversation_id=conversation.id)):
        return await dispatch.dispatch_environment_tool(
            env.id,
            "exec",
            {"command": command},
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            seq_ref=[0],
        )


@pytest.mark.asyncio
async def test_routing_the_move_and_failing_closed_with_two_real_runners(
    db,
    docker,
    cleanup,
    tmp_path,  # noqa: F811
):
    admin = make_actor(await make_user(db, is_admin=True), is_admin=True)
    with real_runner(tmp_path) as alpha, real_runner(tmp_path) as beta:
        a = await sandbox_runners.create_runner(
            admin, SandboxRunnerCreate(display_name="Alpha", base_url=alpha.url)
        )
        b = await sandbox_runners.create_runner(
            admin, SandboxRunnerCreate(display_name="Beta", base_url=beta.url)
        )
        for row in (a, b):
            await sandbox_runners.set_token(admin, row.id, TOKEN)
        checked = await sandbox_runners.check_runner(b.id)
        assert checked.check_ok is True and checked.reported_runner_id == beta.runner_id
        assert (await sandbox_runners.check_runner(a.id)).reported_runner_id == alpha.runner_id

        env = await svc.create_execution_environment(
            admin,
            ExecutionEnvironmentCreate(
                display_name=f"Two real {uuid.uuid4().hex[:6]}",
                packages=[],
                exec_tool_enabled=True,
                runner_id=b.id,
            ),
        )
        cleanup.append(str(env.id))
        while await orchestrator.run_once():
            pass
        assert (await svc.get_execution_environment(env.id)).image_status == "ready"

        user = await make_user(db)
        conversation = await make_conversation(db, user.id)
        result = await _exec(env, user, conversation)
        assert "from-the-box" in result["stdout"]
        # The sandbox is on Beta, labelled with Beta's id; Alpha has none.
        assert len(await _containers(docker, env.id, beta)) == 1
        assert await _containers(docker, env.id, alpha) == []

        # Move to Alpha: Beta's sandbox is deleted, the image is built on Alpha, the next call
        # starts a sandbox on Alpha.
        moved = await svc.update_execution_environment(
            admin, env.id, ExecutionEnvironmentPatch(runner_id=a.id)
        )
        assert moved.runner.display_name == "Alpha"
        assert await _containers(docker, env.id, beta) == []
        while await orchestrator.run_once():
            pass
        await _exec(env, user, conversation)
        assert len(await _containers(docker, env.id, alpha)) == 1
        assert await _containers(docker, env.id, beta) == []

        # Alpha stops: the call fails closed naming it; Beta is never asked in its place.
        alpha.stop()
        with pytest.raises(ModelRetry) as exc:
            await _exec(env, user, conversation)
        assert "The Alpha runner is not reachable" in str(exc.value)
        assert await _containers(docker, env.id, beta) == []
        # The check records it, and the health summary names it.
        assert (await sandbox_runners.check_runner(a.id)).check_ok is False
        assert await sandbox_runners.health_summary() == (False, "Alpha")

        # Left-over sandbox of the stopped runner: its sweep removes it when it is back; here we
        # just clean the daemon.
        for container in await _containers(docker, env.id, alpha):
            await container.delete(force=True)


@pytest.mark.asyncio
async def test_a_runner_that_serves_tls_is_reached_with_its_private_ca(db, tmp_path):  # noqa: F811
    admin = make_actor(await make_user(db, is_admin=True), is_admin=True)
    cert, key = write_self_signed_pair(tmp_path)
    with real_runner(
        tmp_path, SANDBOX_RUNNER_TLS_CERT=str(cert), SANDBOX_RUNNER_TLS_KEY=str(key)
    ) as remote:
        row = await sandbox_runners.create_runner(
            admin, SandboxRunnerCreate(display_name="Remote", base_url=remote.url)
        )
        await sandbox_runners.set_token(admin, row.id, TOKEN)
        # No CA: the system trust store does not know the certificate.
        without = await sandbox_runners.check_runner(row.id)
        assert without.check_ok is False and "certificate" in without.check_error
        # With its private CA the same runner is reachable.
        await sandbox_runners.update_runner(
            admin, row.id, SandboxRunnerPatch(tls_ca=cert.read_text())
        )
        with_ca = await sandbox_runners.check_runner(row.id)
        assert with_ca.check_ok is True and with_ca.reported_runner_id == remote.runner_id
