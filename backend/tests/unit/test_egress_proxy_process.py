"""`python -m backend.egress_proxy` as a real subprocess.

The boot refusals (one CRITICAL line, exit 1), and a real start: the
process binds EGRESS_PROXY_BIND, refuses a private destination with a 403
and logs one JSON line for it, and stops on SIGTERM. Also the worker's
refusal of the egress-proxy role (`uvicorn backend.main:app`'s is in the
lifespan tests).
"""

from __future__ import annotations

import json
import signal
import socket
import subprocess
import sys
import time

import pytest

from backend.tests.unit.test_sandbox_runner_process import (
    _REPO_ROOT,
    _env,
    _free_port,
    _run,
    _single_critical,
)


@pytest.mark.parametrize("role", [None, "all", "web", "worker", "sandbox-runner"])
def test_refuses_any_role_but_egress_proxy(tmp_path, role):
    overrides = {} if role is None else {"PROCESS_ROLE": role}
    env = _env(tmp_path, **overrides)  # PROCESS_ROLE is scrubbed when not overridden
    message = _single_critical(_run(["-m", "backend.egress_proxy"], env))
    assert "PROCESS_ROLE=egress-proxy" in message


@pytest.mark.parametrize("bind", ["nonsense", "0.0.0.0:", "0.0.0.0:99999", ":3128"])
def test_refuses_a_bad_bind(tmp_path, bind):
    env = _env(tmp_path, PROCESS_ROLE="egress-proxy", EGRESS_PROXY_BIND=bind)
    assert "EGRESS_PROXY_BIND" in _single_critical(_run(["-m", "backend.egress_proxy"], env))


def test_worker_refuses_the_egress_proxy_role(tmp_path):
    env = _env(tmp_path, PROCESS_ROLE="egress-proxy")
    message = _single_critical(_run(["-m", "backend.worker"], env))
    assert "python -m backend.egress_proxy" in message


def _wait_for_port(port: int, process: subprocess.Popen) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(f"the proxy exited: {process.communicate()}")
        try:
            socket.create_connection(("127.0.0.1", port), 0.5).close()
            return
        except OSError:
            time.sleep(0.1)
    raise AssertionError("the proxy never listened")


def test_a_real_start_without_a_rules_file_refuses_everything_and_stops_on_sigterm(tmp_path):
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, "-m", "backend.egress_proxy"],
        cwd=_REPO_ROOT,
        env=_env(
            tmp_path,
            PROCESS_ROLE="egress-proxy",
            EGRESS_PROXY_BIND=f"127.0.0.1:{port}",
            LOG_LEVEL="INFO",
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for_port(port, process)
        with socket.create_connection(("127.0.0.1", port), 5) as sock:
            sock.sendall(
                b"CONNECT 169.254.169.254:80 HTTP/1.1\r\n"
                b"Proxy-Authorization: Basic c2VrcmV0\r\n\r\n"
            )
            sock.settimeout(5)
            response = b""
            while chunk := sock.recv(4096):
                response += chunk
        # No rules file at the fixed path: fail closed, every connection refused.
        assert response.startswith(b"HTTP/1.1 503 Service Unavailable\r\n")
        process.send_signal(signal.SIGTERM)
        _out, err = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert process.returncode == 0, err
    records = []
    for line in err.splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    [connection] = [r for r in records if r.get("msg") == "egress connection"]
    assert connection["host"] == "169.254.169.254" and connection["port"] == 80
    assert connection["decision"] == "refused_no_rules" and connection["ip"] is None
    assert connection["source_ip"] == "127.0.0.1" and "duration_ms" in connection
    assert "c2VrcmV0" not in err
    assert any(r.get("msg") == "Egress proxy stopped" for r in records)
