"""Static guard: the runner client has one door; the runner settings are seed-only.

What the signatures already enforce (``get_runner_client(endpoint)``, ``client_for_recorded(...,
allow_disabled=)`` and ``start_sandbox(..., runner_id=)`` are required) is NOT re-checked here; the
routing tests (``backend/tests/integration/sandbox_runners``) prove by mutation that each caller
reaches the right runner. This walks every module of ``backend/`` (outside the tests) for the two
things a signature cannot say: only the client module builds ``SandboxRunnerClient`` (everyone else
asks the registry, which knows disabled and recorded), and the runner env vars are read only by the
seed, the backend's boot check and the runner itself.
"""

from __future__ import annotations

import ast
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]

#: Modules that may build the client class directly.
CLIENT_MODULE = BACKEND / "sandbox_runner" / "client.py"
#: Modules that may read the runner env vars (seed-only: seed and runner).
ENV_RESOLVERS = {"resolve_runner_url", "resolve_runner_token", "resolve_runner_ca"}
ENV_ALLOWED = {
    "backend/sandbox_runner",
    "backend/main.py",
    "backend/services/sandbox_runners.py",
}


def _sources():
    for path in BACKEND.rglob("*.py"):
        rel = path.relative_to(BACKEND.parent).as_posix()
        if "/tests/" in rel or "/migrations/" in rel:
            continue
        yield rel, ast.parse(path.read_text(), filename=rel)


def _calls(tree: ast.AST, name: str):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if called == name:
                yield node


def _violations(name: str, ok) -> list[str]:
    found = []
    for rel, tree in _sources():
        for node in _calls(tree, name):
            if not ok(node):
                found.append(f"{rel}:{node.lineno}")
    return found


def test_only_the_client_module_builds_the_client_class():
    bad = [
        f"{rel}:{n.lineno}"
        for rel, tree in _sources()
        for n in _calls(tree, "SandboxRunnerClient")
        if rel != "backend/sandbox_runner/client.py"
    ]
    assert not bad, bad


def test_the_runner_env_vars_are_seed_only():
    """Only the seed (and the backend's boot check, and the runner itself) read them."""
    bad = []
    for rel, tree in _sources():
        if any(rel == a or rel.startswith(a + "/") for a in ENV_ALLOWED):
            continue
        for name in ENV_RESOLVERS:
            bad += [f"{rel}:{n.lineno} {name}" for n in _calls(tree, name)]
    assert not bad, bad
