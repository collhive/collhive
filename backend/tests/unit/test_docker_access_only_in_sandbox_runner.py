"""Only the sandbox runner talks to Docker (lint; maintainer,
2026-10-12).

The runner (`backend/sandbox_runner/`) is the ONLY holder of the Docker
socket and the only code that reaches Docker. `.importlinter` enforces the
import half (contracts 7-9: aiodocker only in the runner, no `docker` /
`python_on_whales` anywhere); this static scan covers what an import graph
cannot see, in the style of `test_no_bare_env_reads.py`. Scanning every
module in `backend/` outside `backend/tests/` and the runner package, it
fails on:

  - a string literal containing `docker.sock` or `DOCKER_HOST` (string
    literals, not comments: a comment reaches nothing);
  - a `subprocess.*` / `os.system`/`os.popen` /
    `asyncio.create_subprocess_exec|shell` call whose program is `docker`
    (or `docker-compose`);
  - an import of `docker`, `python_on_whales` or `aiodocker` — including a
    dynamic one, `importlib.import_module("aiodocker")` / `__import__(...)`
    with the name as a literal.

Out of scope, deliberately: a docker argv or a module name held in a
variable (`prog = "docker"; subprocess.run([prog])`) — that needs data-flow
analysis; the import-linter contracts and code review cover the rest.

It also parses `docker-compose.prod.yml` and fails if any service other
than `sandbox-runner` mounts the Docker socket (`/var/run/docker.sock` or
`/run/docker.sock`), binds the `/var/run` or `/run` directories (or
anything under them), or sets `DOCKER_HOST` in its environment.

Every rule is proven to bite by `test_each_rule_catches_its_violation`,
which runs the same scanner over planted sources. Hermetic: pure AST and
YAML parsing, nothing imported from the scanned modules, no database.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BACKEND_ROOT = _REPO_ROOT / "backend"
_COMPOSE_PROD = _REPO_ROOT / "docker-compose.prod.yml"
_RUNNER_PACKAGE = _BACKEND_ROOT / "sandbox_runner"
_RUNNER_SERVICE = "sandbox-runner"
_SOCKET = "/var/run/docker.sock"

_EXCLUDED_DIR_NAMES = {"tests", "__pycache__"}

_FORBIDDEN_STRINGS = ("docker.sock", "DOCKER_HOST")
_FORBIDDEN_MODULES = ("docker", "python_on_whales", "aiodocker")
_SUBPROCESS_FUNCS = {
    ("subprocess", "run"),
    ("subprocess", "Popen"),
    ("subprocess", "call"),
    ("subprocess", "check_call"),
    ("subprocess", "check_output"),
    ("subprocess", "getoutput"),
    ("subprocess", "getstatusoutput"),
    ("asyncio", "create_subprocess_exec"),
    ("asyncio", "create_subprocess_shell"),
    ("os", "system"),
    ("os", "popen"),
}
# The bare names those functions go by after `from subprocess import run`.
_SUBPROCESS_NAMES = {name for _module, name in _SUBPROCESS_FUNCS}
_DOCKER_PROGRAM = re.compile(r"^\s*(?:\S*/)?docker(?:-compose)?(?:\s|$)")

# (path relative to the repo root, the literal) -> why it may appear. Keep it
# SHORT: a new entry needs a real reason, not "the test complained".
_ALLOWLIST: dict[tuple[str, str], str] = {
    ("backend/constants.py", "DOCKER_HOST"): (
        "ENV_DOCKER_HOST — CLAUDE.md puts every env var's ENV_ constant in "
        "backend/constants.py; only backend/sandbox_runner/config.py reads it"
    ),
}


def _is_docker_program(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return bool(_DOCKER_PROGRAM.match(node.value))
    if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
        return _is_docker_program(node.elts[0])
    if isinstance(node, ast.Starred):
        return _is_docker_program(node.value)
    return False


def _subprocess_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return (func.value.id, func.attr) in _SUBPROCESS_FUNCS
    return isinstance(func, ast.Name) and func.id in _SUBPROCESS_NAMES


def _dynamic_import(node: ast.Call) -> bool:
    """`importlib.import_module("aiodocker")`, `import_module(...)`,
    `__import__("docker")` — with the module name as a literal."""
    func = node.func
    is_import = (isinstance(func, ast.Attribute) and func.attr == "import_module") or (
        isinstance(func, ast.Name) and func.id in ("import_module", "__import__")
    )
    if not is_import or not node.args:
        return False
    first = node.args[0]
    return (
        isinstance(first, ast.Constant)
        and isinstance(first.value, str)
        and first.value.split(".", 1)[0] in _FORBIDDEN_MODULES
    )


def _imports_forbidden(node: ast.AST) -> str | None:
    names: list[str] = []
    if isinstance(node, ast.Import):
        names = [alias.name for alias in node.names]
    elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
        names = [node.module]
    for name in names:
        top = name.split(".", 1)[0]
        if top in _FORBIDDEN_MODULES:
            return top
    return None


def scan_source(
    source: str, rel_path: str, allowed_used: set[tuple[str, str]] | None = None
) -> list[str]:
    """Every Docker-access violation in one module's source; allowlisted
    literals it met are added to *allowed_used* (for the stale check)."""
    violations = []
    for node in ast.walk(ast.parse(source, filename=rel_path)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for needle in _FORBIDDEN_STRINGS:
                if needle not in node.value:
                    continue
                if (rel_path, node.value) in _ALLOWLIST:
                    if allowed_used is not None:
                        allowed_used.add((rel_path, node.value))
                    continue
                violations.append(f"{rel_path}:{node.lineno} -- string mentions {needle!r}")
        elif isinstance(node, ast.Call) and _subprocess_call(node):
            if node.args and _is_docker_program(node.args[0]):
                violations.append(f"{rel_path}:{node.lineno} -- runs the docker CLI")
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            module = _imports_forbidden(node)
            if module is not None:
                violations.append(f"{rel_path}:{node.lineno} -- imports {module}")
        if isinstance(node, ast.Call) and _dynamic_import(node):
            violations.append(f"{rel_path}:{node.lineno} -- imports a Docker client dynamically")
    return violations


def _scanned_files() -> list[Path]:
    files = []
    for path in sorted(_BACKEND_ROOT.rglob("*.py")):
        if _EXCLUDED_DIR_NAMES & set(path.relative_to(_BACKEND_ROOT).parts):
            continue
        if path.is_relative_to(_RUNNER_PACKAGE):
            continue
        files.append(path)
    return files


_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")
_RUN_DIRS = ("/var/run", "/run")


def _volume_source(volume: Any) -> str:
    if isinstance(volume, dict):
        return str(volume.get("source", ""))
    return str(volume).split(":", 1)[0]


def _reaches_docker(source: str) -> bool:
    path = source.rstrip("/")
    if path in _SOCKETS:
        return True
    return any(path == d or path.startswith(d + "/") for d in _RUN_DIRS)


def compose_socket_holders(compose: dict) -> list[str]:
    """Every compose service that mounts the Docker socket, binds the
    `/var/run` or `/run` directories (or anything under them), or sets
    `DOCKER_HOST` in its environment."""
    holders = []
    for name, service in (compose.get("services") or {}).items():
        mounts = any(_reaches_docker(_volume_source(v)) for v in service.get("volumes") or [])
        env = service.get("environment") or {}
        if isinstance(env, list):
            env = dict(item.split("=", 1) if "=" in item else (item, "") for item in env)
        if mounts or "DOCKER_HOST" in env:
            holders.append(name)
    return holders


def test_the_scan_sees_the_tree():
    files = _scanned_files()
    assert len(files) > 100, "the scan found almost nothing -- is the path wrong?"
    assert not any(f.is_relative_to(_RUNNER_PACKAGE) for f in files)
    assert (_BACKEND_ROOT / "main.py") in files


def test_only_the_sandbox_runner_reaches_docker():
    violations = []
    seen_allowed: set[tuple[str, str]] = set()
    for path in _scanned_files():
        rel = path.relative_to(_REPO_ROOT).as_posix()
        violations += scan_source(path.read_text(), rel, seen_allowed)
    assert not violations, (
        "Docker access outside backend/sandbox_runner/ (the runner is the only "
        "holder of the Docker socket):\n" + "\n".join(violations)
    )
    stale = set(_ALLOWLIST) - seen_allowed
    assert not stale, f"stale allowlist entries (moved/removed?): {sorted(stale)}"


def test_only_the_sandbox_runner_service_mounts_the_docker_socket():
    compose = yaml.safe_load(_COMPOSE_PROD.read_text())
    assert compose_socket_holders(compose) == [_RUNNER_SERVICE]


# --- every rule bites ---------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        'PATH = "/var/run/docker.sock"\n',
        'url = "unix:///var/run/docker.sock"\n',
        'name = "DOCKER_HOST"\n',
        'os.environ.get("DOCKER_HOST")\n',
        'subprocess.run(["docker", "ps"])\n',
        'subprocess.Popen(["/usr/bin/docker", "run", "x"])\n',
        'subprocess.check_output("docker ps", shell=True)\n',
        'subprocess.run(("docker-compose", "up"))\n',
        'asyncio.create_subprocess_exec("docker", "ps")\n',
        'asyncio.create_subprocess_shell("docker rm -f x")\n',
        'os.system("docker ps")\n',
        'run(["docker", "ps"])\n',
        "import docker\n",
        "import docker.errors\n",
        "from docker import from_env\n",
        "import python_on_whales\n",
        "from python_on_whales import docker\n",
        "import aiodocker\n",
        "from aiodocker.exceptions import DockerError\n",
        'importlib.import_module("aiodocker")\n',
        'import_module("docker.errors")\n',
        '__import__("python_on_whales")\n',
    ],
)
def test_each_rule_catches_its_violation(source):
    assert scan_source(source, "backend/services/planted.py"), source


@pytest.mark.parametrize(
    "source",
    [
        "# the compose service mounts /var/run/docker.sock\n",
        'subprocess.run(["dockerd-rootless-check"])\n',
        'subprocess.run(["git", "status"])\n',
        'label = "collhive.managed"\n',
        "import dockerfile_parse\n",
        "from .docker import helper\n",
        'importlib.import_module("backend.services.skills")\n',
        "importlib.import_module(name)\n",
    ],
)
def test_what_is_not_docker_access_passes(source):
    assert scan_source(source, "backend/services/planted.py") == []


def test_the_allowlist_is_per_file():
    """The ENV_DOCKER_HOST name is allowed in constants.py and nowhere else."""
    assert scan_source('ENV_DOCKER_HOST = "DOCKER_HOST"\n', "backend/constants.py") == []
    assert scan_source('ENV_DOCKER_HOST = "DOCKER_HOST"\n', "backend/main.py")


@pytest.mark.parametrize(
    ("services", "holders"),
    [
        ({"sandbox-runner": {"volumes": [f"{_SOCKET}:{_SOCKET}"]}}, ["sandbox-runner"]),
        (
            {
                "sandbox-runner": {"volumes": [f"{_SOCKET}:{_SOCKET}"]},
                "backend": {"volumes": [f"{_SOCKET}:{_SOCKET}:ro"]},
            },
            ["sandbox-runner", "backend"],
        ),
        (
            {"worker": {"volumes": [{"type": "bind", "source": _SOCKET, "target": "/d.sock"}]}},
            ["worker"],
        ),
        ({"backend": {"volumes": ["backend_logs:/app/backend/logs"]}}, []),
        ({"backend": {"volumes": ["/run/docker.sock:/var/run/docker.sock"]}}, ["backend"]),
        ({"worker": {"volumes": ["/var/run:/host-run:ro"]}}, ["worker"]),
        ({"worker": {"volumes": ["/run/user/1000:/x"]}}, ["worker"]),
        ({"web": {"environment": {"DOCKER_HOST": "tcp://10.0.0.1:2375"}}}, ["web"]),
        ({"web": {"environment": ["DOCKER_HOST=unix:///x.sock"]}}, ["web"]),
        ({"web": {"volumes": ["./data/run:/data/run"]}}, []),
    ],
)
def test_the_compose_check_finds_every_socket_holder(services, holders):
    assert compose_socket_holders({"services": services}) == holders


# --- backend.main reaches the runner only through embedded's start/stop ----------------

_EMBEDDED = "backend.sandbox_runner.embedded"


def embedded_import_violations(source: str, rel_path: str) -> list[str]:
    """Contract 10 lets `backend.main` import `embedded`; this pins WHAT it
    may take from there: only `embedded.__all__` (start/stop), by name —
    never the module object (whose attributes include DockerHandle,
    SandboxService, create_runner_app) nor anything else."""
    import backend.sandbox_runner.embedded as embedded

    allowed = set(embedded.__all__)
    violations = []
    for node in ast.walk(ast.parse(source, filename=rel_path)):
        if isinstance(node, ast.ImportFrom) and node.module == _EMBEDDED:
            for alias in node.names:
                if alias.name not in allowed:
                    violations.append(f"{rel_path}:{node.lineno} -- takes {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module == "backend.sandbox_runner":
            if any(alias.name == "embedded" for alias in node.names):
                violations.append(f"{rel_path}:{node.lineno} -- imports the embedded module")
        elif isinstance(node, ast.Import):
            if any(alias.name == _EMBEDDED for alias in node.names):
                violations.append(f"{rel_path}:{node.lineno} -- imports the embedded module")
    return violations


def test_embedded_exports_only_start_and_stop():
    import backend.sandbox_runner.embedded as embedded

    assert set(embedded.__all__) == {"EmbeddedRunner", "start_embedded_runner"}
    assert not hasattr(embedded.EmbeddedRunner, "server")


def test_backend_main_takes_only_start_and_stop_from_embedded():
    main = _BACKEND_ROOT / "main.py"
    assert embedded_import_violations(main.read_text(), "backend/main.py") == []


@pytest.mark.parametrize(
    "source",
    [
        f"from {_EMBEDDED} import DockerHandle\n",
        f"from {_EMBEDDED} import SandboxService\n",
        f"from {_EMBEDDED} import create_runner_app\n",
        f"import {_EMBEDDED}\n",
        f"import {_EMBEDDED} as e\n",
        "from backend.sandbox_runner import embedded\n",
    ],
)
def test_the_embedded_rule_bites(source):
    assert embedded_import_violations(source, "backend/main.py")
