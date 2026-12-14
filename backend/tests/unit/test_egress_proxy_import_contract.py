"""The egress proxy's import contract (11 in `.importlinter`), proven to bite
(egress).

Same shadow-repo mechanism as `test_sandbox_runner_import_contract.py`: a
symlink farm of the real `backend/` with one planted module in
`backend/egress_proxy/`. The real tree is never written to.
"""

from __future__ import annotations

import configparser

import pytest

from backend.tests.unit.test_import_contracts import _REPO_ROOT, _run_lint_imports
from backend.tests.unit.test_sandbox_runner_import_contract import (
    _NOT_CODE_DIRS,
    _shadow_repo_with,
)

EGRESS_CORE_ONLY = "backend.egress_proxy imports only constants, env, process_role and logging"

# What the proxy may import from backend (contract 11's own comment).
_ALLOWED = {"backend.constants", "backend.env", "backend.process_role", "backend.telemetry"}


def _broken(stdout: str) -> bool:
    return any(
        line.startswith(EGRESS_CORE_ONLY) and " BROKEN" in line for line in stdout.splitlines()
    )


@pytest.mark.parametrize(
    "violation",
    [
        "import backend.db.session\n",
        "from backend.services import skills\n",
        "import sqlalchemy\n",
        "import backend.main\n",
        "import backend.worker\n",
        "from backend.sandbox_runner import config\n",
        "from backend.sandbox_runner.docker_backend import DockerHandle\n",
        "import aiodocker\n",
        "import fastapi\n",
        "import uvicorn\n",
        "import httpx2\n",
        "import aiohttp\n",
        "from backend.telemetry.writer import write_trace_event\n",
        "import backend.orchestrator\n",
        "import backend.environments.image\n",
    ],
)
def test_contract_11_bites(tmp_path, violation):
    result = _run_lint_imports(_shadow_repo_with(tmp_path, "egress_proxy", violation))
    assert result.returncode != 0, result.stdout
    assert _broken(result.stdout), result.stdout


@pytest.mark.parametrize(
    "allowed",
    [
        "import asyncio, ipaddress, socket\n",
        "from backend.constants import EGRESS_PROXY_ALLOWED_PORTS\n",
        "from backend.env import load_backend_env\n",
        "from backend.process_role import resolve_process_roles\n",
        "from backend.telemetry.logging import configure_process_logging\n",
    ],
)
def test_the_proxy_may_use_constants_env_roles_and_logging(tmp_path, allowed):
    result = _run_lint_imports(_shadow_repo_with(tmp_path, "egress_proxy", allowed))
    assert result.returncode == 0, result.stdout


def test_contract_11_forbids_every_other_top_level_module():
    """A new top-level module of backend must join contract 11's forbidden
    list (or, deliberately, the allowed set above)."""
    config = configparser.ConfigParser(inline_comment_prefixes=None)
    config.read(_REPO_ROOT / ".importlinter")
    forbidden = {
        line.strip()
        for line in config["importlinter:contract:11"]["forbidden_modules"].splitlines()
        if line.strip().startswith("backend.")
    }
    expected = set()
    for entry in (_REPO_ROOT / "backend").iterdir():
        if entry.name in ("egress_proxy", "tests") or entry.name in _NOT_CODE_DIRS:
            continue
        if entry.is_dir():
            expected.add(f"backend.{entry.name}")
        elif entry.suffix == ".py" and entry.name != "__init__.py":
            expected.add(f"backend.{entry.stem}")
    # The telemetry package is allowed for its logging module only.
    expected = (expected - _ALLOWED) | {"backend.telemetry.writer", "backend.telemetry.progress"}
    assert forbidden == expected
    telemetry = {p.stem for p in (_REPO_ROOT / "backend" / "telemetry").glob("*.py")}
    assert telemetry == {"__init__", "logging", "writer", "progress"}, (
        "a new telemetry module: decide"
    )
