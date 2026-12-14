"""Tests for backend/env.py (the backend/.env.dev loader).

- backend/.env.dev present -> loaded.
- absent -> no-op, nothing loaded.
- a shell-exported var always wins over the file (`override=False`).
- the suite never reads a developer's real file (conftest redirect).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from backend import env as env_module
from backend.env import load_backend_env

_TEST_VAR = "BACKEND_ENV_TEST_VAR"


@pytest.fixture(autouse=True)
def _clean_test_var():
    """load_dotenv writes straight to os.environ, bypassing monkeypatch's
    setenv/delenv tracking, so clean up by hand."""
    os.environ.pop(_TEST_VAR, None)
    yield
    os.environ.pop(_TEST_VAR, None)


def test_loads_dev_env_file_when_present(tmp_path, monkeypatch):
    dev_file = tmp_path / ".env.dev"
    dev_file.write_text(f"{_TEST_VAR}=from-dev-file\n")
    monkeypatch.setattr(env_module, "_ENV_FILE", dev_file)

    load_backend_env()

    assert os.environ[_TEST_VAR] == "from-dev-file"


def test_file_absent_is_a_silent_noop(tmp_path, monkeypatch):
    monkeypatch.setattr(env_module, "_ENV_FILE", tmp_path / ".env.dev")

    load_backend_env()

    assert _TEST_VAR not in os.environ


def test_shell_export_wins_over_dev_file(tmp_path, monkeypatch):
    """`override=False`: a shell-exported value is never clobbered by the file."""
    dev_file = tmp_path / ".env.dev"
    dev_file.write_text(f"{_TEST_VAR}=from-dev-file\n")
    monkeypatch.setattr(env_module, "_ENV_FILE", dev_file)
    monkeypatch.setenv(_TEST_VAR, "from-shell")

    load_backend_env()

    assert os.environ[_TEST_VAR] == "from-shell"


def test_the_suite_never_reads_the_developers_env_file():
    """backend/tests/conftest.py points the loader away from
    backend/.env.dev, so a developer's local DEV_AUTH_BYPASS=true
    cannot reach the test process. Fails if that redirect is removed."""
    real_dir = Path(env_module.__file__).parent
    assert env_module._ENV_FILE != real_dir / ".env.dev"
    assert not env_module._ENV_FILE.exists()
    before = dict(os.environ)
    load_backend_env()
    assert dict(os.environ) == before
