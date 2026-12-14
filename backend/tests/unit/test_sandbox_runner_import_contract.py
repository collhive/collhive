"""The sandbox runner's import contracts (6-10 in `.importlinter`), each
proven to bite.

Same shadow-repo mechanism as `test_import_contracts.py`: a symlink farm of
the real `backend/` under `tmp_path`, with one planted module in one
package. The real tree is never written to.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.tests.unit.test_import_contracts import _REPO_ROOT, _run_lint_imports

NO_DB = "backend.sandbox_runner has no database access"
AIODOCKER_IN_BACKEND = "only backend.sandbox_runner.docker_backend imports aiodocker"
AIODOCKER_PROTECTED = "only backend.sandbox_runner may import aiodocker (protected)"
NO_OTHER_DOCKER_CLIENT = "nothing in backend imports another Docker client"
RUNNER_SERVER_PRIVATE = "only the runner itself imports the runner's server side"


def _shadow_repo_with(tmp_path: Path, package: str, source: str) -> Path:
    """`backend/` symlinked, except *package* (a directory under backend/),
    whose entries are symlinked one by one next to the planted module."""
    shadow_backend = tmp_path / "backend"
    shadow_package = shadow_backend / package
    shadow_package.mkdir(parents=True)
    real_backend = _REPO_ROOT / "backend"
    for entry in real_backend.iterdir():
        if entry.name in ("__pycache__", package):
            continue
        (shadow_backend / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    for entry in (real_backend / package).iterdir():
        if entry.name == "__pycache__":
            continue
        (shadow_package / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    (shadow_package / "_scratch_violation.py").write_text(source)
    (tmp_path / ".importlinter").write_text((_REPO_ROOT / ".importlinter").read_text())
    return tmp_path


def _broken(stdout: str) -> set[str]:
    return {
        name
        for name in (
            NO_DB,
            AIODOCKER_IN_BACKEND,
            AIODOCKER_PROTECTED,
            NO_OTHER_DOCKER_CLIENT,
            RUNNER_SERVER_PRIVATE,
        )
        if any(line.startswith(name) and " BROKEN" in line for line in stdout.splitlines())
    }


@pytest.mark.parametrize(
    ("package", "violation", "expected"),
    [
        # Contract 6: the runner reaches no database and no web tier.
        ("sandbox_runner", "import backend.db.session\n", {NO_DB}),
        ("sandbox_runner", "from backend.services import skills\n", {NO_DB}),
        ("sandbox_runner", "import sqlalchemy\n", {NO_DB}),
        ("sandbox_runner", "import backend.main\n", {NO_DB}),
        # Contracts 7 + 8: aiodocker outside the runner.
        ("services", "import aiodocker\n", {AIODOCKER_IN_BACKEND, AIODOCKER_PROTECTED}),
        (
            "api",
            "from aiodocker.exceptions import DockerError\n",
            {AIODOCKER_IN_BACKEND, AIODOCKER_PROTECTED},
        ),
        # Contract 7 alone: aiodocker in the runner, but not its Docker module.
        ("sandbox_runner", "import aiodocker\n", {AIODOCKER_IN_BACKEND}),
        # Contract 9: any other Docker client, anywhere.
        ("services", "import docker\n", {NO_OTHER_DOCKER_CLIENT}),
        ("sandbox_runner", "import python_on_whales\n", {NO_OTHER_DOCKER_CLIENT}),
        # Contract 10: the runner's own wrappers are no way around 7-8.
        (
            "services",
            "from backend.sandbox_runner.docker_backend import DockerHandle\n",
            {RUNNER_SERVER_PRIVATE},
        ),
        (
            "api",
            "from backend.sandbox_runner.sandboxes import SandboxService\n",
            {RUNNER_SERVER_PRIVATE},
        ),
        (
            "agents",
            "from backend.sandbox_runner.app import create_runner_app\n",
            {RUNNER_SERVER_PRIVATE},
        ),
        ("automations", "import backend.sandbox_runner.lease\n", {RUNNER_SERVER_PRIVATE}),
        (
            "services",
            "from backend.sandbox_runner.embedded import start_embedded_runner\n",
            {RUNNER_SERVER_PRIVATE},
        ),
    ],
)
def test_each_contract_bites(tmp_path, package, violation, expected):
    result = _run_lint_imports(_shadow_repo_with(tmp_path, package, violation))
    assert result.returncode != 0, result.stdout
    assert _broken(result.stdout) == expected, result.stdout


@pytest.mark.parametrize(
    "allowed",
    [
        "import json\n",
        "from backend.sandbox_runner.client import get_runner_client\n",
        "from backend.sandbox_runner.schemas import ExecResponse\n",
        "from backend.sandbox_runner.config import resolve_runner_url\n",
    ],
)
def test_callers_may_use_the_client_schemas_and_config(tmp_path, allowed):
    result = _run_lint_imports(_shadow_repo_with(tmp_path, "services", allowed))
    assert result.returncode == 0, result.stdout


def test_contract_10_covers_every_top_level_module():
    """A new top-level package must join contract 10's sources, or it could
    import the runner's server side unseen."""
    import configparser

    config = configparser.ConfigParser(inline_comment_prefixes=None)
    config.read(_REPO_ROOT / ".importlinter")
    sources = {
        line.strip()
        for line in config["importlinter:contract:10"]["source_modules"].splitlines()
        if line.strip() and not line.strip().startswith(";")
    }
    backend = _REPO_ROOT / "backend"
    expected = set()
    for entry in backend.iterdir():
        if entry.name in ("sandbox_runner", "tests") or entry.name in _NOT_CODE_DIRS:
            continue
        # Any directory counts, package or namespace package (no __init__.py):
        # both are importable, so both could reach the runner's server side.
        if entry.is_dir():
            expected.add(f"backend.{entry.name}")
        elif entry.suffix == ".py" and entry.name != "__init__.py":
            expected.add(f"backend.{entry.stem}")
    assert sources == expected


# Directories under backend/ that hold no importable backend code (an explicit
# list, so a new code directory without __init__.py cannot slip past the check
# above). ``service_runtime`` is the shims copied into service images: they run inside sandboxes,
# are never imported as ``backend.*``, and
# import nothing from the backend (asserted by their own tests).
_NOT_CODE_DIRS = {"__pycache__", "logs", "service_runtime"}


# The runner modules a caller may import (contract 10's own comment):
# everything else in the package is server side and must be forbidden.
_CALLER_SURFACE = {"__init__", "__main__", "client", "schemas", "config"}


def test_contract_10_forbids_every_server_side_runner_module():
    """A new module in backend/sandbox_runner/ (the `images`, say) is server
    side unless it is the caller surface, and must join the forbidden list."""
    import configparser

    config = configparser.ConfigParser(inline_comment_prefixes=None)
    config.read(_REPO_ROOT / ".importlinter")
    forbidden = {
        line.strip()
        for line in config["importlinter:contract:10"]["forbidden_modules"].splitlines()
        if line.strip() and not line.strip().startswith(";")
    }
    package = _REPO_ROOT / "backend" / "sandbox_runner"
    expected = {
        f"backend.sandbox_runner.{entry.stem}"
        for entry in package.glob("*.py")
        if entry.stem not in _CALLER_SURFACE
    }
    assert forbidden == expected
