"""A worker that seals or opens users' data refuses the dev-default encryption key in
production: a chat runner, and the scheduler / housekeeping worker that announces
automation runs on the send-only bus. Run in a subprocess: importing the worker
module checks its roles and exits at once on a refusal."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest


def _import_worker(roles: str, environment: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PROCESS_ROLE": "worker",
        "WORKER_ROLES": roles,
        "ENVIRONMENT": environment,
    }
    env.pop("MESSAGE_ENCRYPTION_KEY", None)
    return subprocess.run(
        [sys.executable, "-c", "import backend.worker"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize("roles", ["scheduler", "housekeeping", "chat"])
def test_a_worker_that_talks_to_users_refuses_the_dev_default_key_in_production(roles):
    done = _import_worker(roles, "production")
    assert done.returncode == 1
    assert "MESSAGE_ENCRYPTION_KEY is using the insecure dev default" in done.stderr + done.stdout


def test_the_same_worker_starts_outside_production():
    assert _import_worker("scheduler", "development").returncode == 0


def test_a_worker_that_only_builds_environments_is_not_asked_for_the_key():
    assert _import_worker("orchestrator", "production").returncode == 0
