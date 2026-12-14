"""No ``system_prompt=`` keyword and no ``@<agent>.system_prompt``
decorator anywhere in ``backend/`` (outside tests).

pydantic-ai adds ``system_prompt`` parts only when the run's message history is
empty, and our stored history carries no system part, so such a prompt vanishes
from a conversation's second turn on. Per-run prompts go in ``instructions=``,
which is sent on every request. Hermetic AST scan.
"""

from __future__ import annotations

import ast
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BACKEND_ROOT = _REPO_ROOT / "backend"
_EXCLUDED_DIR_NAMES = {"tests", "__pycache__"}


def _hits(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "system_prompt":
                    found.append((kw.value.lineno, "system_prompt= keyword"))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                target = dec.func if isinstance(dec, ast.Call) else dec
                if isinstance(target, ast.Attribute) and target.attr == "system_prompt":
                    found.append((dec.lineno, "@<agent>.system_prompt decorator"))
    return found


def test_no_system_prompt_in_backend():
    violations: list[str] = []
    for path in sorted(_BACKEND_ROOT.rglob("*.py")):
        if any(part in _EXCLUDED_DIR_NAMES for part in path.relative_to(_BACKEND_ROOT).parts):
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        rel = path.relative_to(_REPO_ROOT).as_posix()
        violations += [f"{rel}:{ln} -- {what}" for ln, what in _hits(tree)]
    assert not violations, (
        "pass the per-run prompt as instructions=, never system_prompt= "
        "(system_prompt parts are dropped once the run has message history):\n"
        + "\n".join(violations)
    )
