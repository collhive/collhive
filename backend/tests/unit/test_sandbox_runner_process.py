"""`python -m backend.sandbox_runner` as a real subprocess.

The boot refusals (one CRITICAL line, exit 1), and real starts: the process
binds SANDBOX_RUNNER_BIND — plain HTTP, or TLS from SANDBOX_RUNNER_TLS_CERT/
_KEY — answers /healthz with the token, refuses without it, and stops on
SIGTERM; the callers' client reaches the TLS runner only when it trusts the
certificate. Also the two other entrypoints' refusal of the sandbox-runner
role (`uvicorn backend.main:app` is covered in the lifespan tests;
`python -m backend.worker` here) and the worker's own caller check.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest

from backend.constants import DEFAULT_SANDBOX_RUNNER_TOKEN
from backend.sandbox_runner.client import SandboxRunnerClient, SandboxRunnerUnavailableError
from backend.tests.fixtures.self_signed_tls import write_self_signed_pair

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRUBBED = (
    "ENVIRONMENT",
    "SANDBOX_RUNNER_TOKEN",
    "SANDBOX_RUNNER_BIND",
    "SANDBOX_RUNNER_URL",
    "SANDBOX_RUNNER_TLS_CERT",
    "SANDBOX_RUNNER_TLS_KEY",
    "SANDBOX_RUNNER_TLS_CA",
    "ENVIRONMENTS_ENABLED",
    "PROCESS_ROLE",
    "WORKER_ROLES",
    "ENVIRONMENT_RUNTIME",
    "ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES",
)


def _env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _SCRUBBED}
    env["LOG_DIR"] = str(tmp_path / "logs")
    env.update(overrides)
    return env


def _run(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, *args],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _critical_lines(output: str) -> list[dict]:
    lines = []
    for raw in output.splitlines():
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if record.get("level") == "CRITICAL":
            lines.append(record)
    return lines


def _single_critical(result: subprocess.CompletedProcess) -> str:
    assert result.returncode == 1
    critical = _critical_lines(result.stderr)
    assert len(critical) == 1, result.stderr
    return critical[0]["msg"]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# --- boot refusals ------------------------------------------------------------------


@pytest.mark.parametrize("role", [None, "all", "web", "worker"])
def test_refuses_any_role_but_sandbox_runner(tmp_path, role):
    overrides = {} if role is None else {"PROCESS_ROLE": role}
    message = _single_critical(_run(["-m", "backend.sandbox_runner"], _env(tmp_path, **overrides)))
    assert "PROCESS_ROLE=sandbox-runner" in message


def test_refuses_a_missing_token_in_production(tmp_path):
    env = _env(tmp_path, PROCESS_ROLE="sandbox-runner", ENVIRONMENT="production")
    message = _single_critical(_run(["-m", "backend.sandbox_runner"], env))
    assert "SANDBOX_RUNNER_TOKEN is not set" in message


def test_refuses_the_dev_token_in_production(tmp_path):
    env = _env(
        tmp_path,
        PROCESS_ROLE="sandbox-runner",
        ENVIRONMENT="production",
        SANDBOX_RUNNER_TOKEN=DEFAULT_SANDBOX_RUNNER_TOKEN,
    )
    assert "insecure dev default" in _single_critical(_run(["-m", "backend.sandbox_runner"], env))


def test_refuses_a_bad_bind(tmp_path):
    env = _env(tmp_path, PROCESS_ROLE="sandbox-runner", SANDBOX_RUNNER_BIND="nonsense")
    assert "SANDBOX_RUNNER_BIND" in _single_critical(_run(["-m", "backend.sandbox_runner"], env))


def test_refuses_half_a_tls_pair(tmp_path):
    cert, _key = write_self_signed_pair(tmp_path)
    env = _env(tmp_path, PROCESS_ROLE="sandbox-runner", SANDBOX_RUNNER_TLS_CERT=str(cert))
    assert "SANDBOX_RUNNER_TLS_KEY" in _single_critical(_run(["-m", "backend.sandbox_runner"], env))


def test_refuses_an_unknown_runtime(tmp_path):
    env = _env(tmp_path, PROCESS_ROLE="sandbox-runner", ENVIRONMENT_RUNTIME="kata")
    message = _single_critical(_run(["-m", "backend.sandbox_runner"], env))
    assert "ENVIRONMENT_RUNTIME" in message and "runsc" in message


def test_refuses_a_bad_output_cap(tmp_path):
    env = _env(tmp_path, PROCESS_ROLE="sandbox-runner", ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES="0")
    message = _single_critical(_run(["-m", "backend.sandbox_runner"], env))
    assert "ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES" in message


def test_worker_refuses_the_sandbox_runner_role(tmp_path):
    env = _env(tmp_path, PROCESS_ROLE="sandbox-runner")
    message = _single_critical(_run(["-m", "backend.worker"], env))
    assert "python -m backend.sandbox_runner" in message


def test_a_worker_reads_no_runner_setting():
    """SANDBOX_RUNNER_URL / _TOKEN / _TLS_CA only seed the Default runner (the
    backend does it at boot); a worker asks the `sandbox_runners` table, so it validates none of
    them at boot and no longer refuses a plain-http URL."""
    source = (_REPO_ROOT / "backend" / "worker.py").read_text()
    assert "check_backend_runner_config" not in source
    assert "SANDBOX_RUNNER_URL" not in source.replace("SANDBOX_RUNNER_URL`", "")


# --- real starts ---------------------------------------------------------------------


@contextmanager
def _running_runner(tmp_path: Path, **overrides: str):
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, "-m", "backend.sandbox_runner"],
        cwd=_REPO_ROOT,
        env=_env(
            tmp_path,
            PROCESS_ROLE="sandbox-runner",
            ENVIRONMENT="production",
            SANDBOX_RUNNER_TOKEN="process-test-token",
            SANDBOX_RUNNER_BIND=f"127.0.0.1:{port}",
            **overrides,
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                assert process.poll() is None, process.communicate()[1]
                assert time.monotonic() < deadline, "the runner never started listening"
                time.sleep(0.2)
        yield port, process
    finally:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=15)
        finally:
            if process.poll() is None:
                process.kill()
    # uvicorn shuts down gracefully, then re-raises the captured SIGTERM
    # under the default handler — the usual "stopped by SIGTERM" status.
    assert process.returncode in (0, -signal.SIGTERM)


def _get_health(port: int, token: str | None) -> tuple[int, dict]:
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    request = urllib.request.Request(f"http://127.0.0.1:{port}/healthz", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        return exc.code, json.load(exc)


def test_serves_healthz_over_http_with_the_token_and_stops_on_sigterm(tmp_path):
    with _running_runner(tmp_path) as (port, _process):
        # This host may or may not run Docker; either answer is well-formed.
        status, body = _get_health(port, "process-test-token")
        assert status == 200
        # The host's capacity is whatever Docker says, or null.
        capacity = {k: body.pop(k) for k in ("host_cpus", "host_memory_mib")}
        assert all(v is None or v > 0 for v in capacity.values()), capacity
        assert body in (
            {"status": "ok", "docker": "reachable", "runner_id": "default", "gpus": []},
            {"status": "degraded", "docker": "unreachable", "runner_id": "default", "gpus": []},
        )
        assert _get_health(port, None)[0] == 401
        assert _get_health(port, "wrong")[0] == 401


@pytest.mark.asyncio
async def test_serves_tls_that_the_client_verifies_against_its_ca(tmp_path):
    cert, key = write_self_signed_pair(tmp_path)
    with _running_runner(
        tmp_path, SANDBOX_RUNNER_TLS_CERT=str(cert), SANDBOX_RUNNER_TLS_KEY=str(key)
    ) as (port, _process):
        trusted = SandboxRunnerClient(
            f"https://localhost:{port}", "process-test-token", ca_file=str(cert)
        )
        assert (await trusted.health()).status in ("ok", "degraded")

        # The system trust store does not know this certificate: refused.
        untrusted = SandboxRunnerClient(f"https://localhost:{port}", "process-test-token")
        with pytest.raises(SandboxRunnerUnavailableError, match="TLS certificate"):
            await untrusted.health()

        # And the TLS runner does not answer plain HTTP.
        with pytest.raises(SandboxRunnerUnavailableError):
            await SandboxRunnerClient(f"http://127.0.0.1:{port}", "process-test-token").health()
