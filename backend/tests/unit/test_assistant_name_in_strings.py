"""The assistant is named "Studio Assistant" in every string an admin can read.

Scans the string literals of backend/ (docstrings, comments, logs and tests aside) for
the old names. A literal split across two source lines is one string for the parser,
so a name broken over a line end cannot hide from this the way it hides from grep."""

from __future__ import annotations

import ast
import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
OLD_NAME = re.compile(r"admin\s+(mcp\s+)?assistant", re.IGNORECASE)
# The log lines are for operators, not admins; the name there is the internal one.
LOGGER_METHODS = {"debug", "info", "warning", "error", "exception", "critical"}


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                ids.add(id(first.value))
    return ids


def _logger_arg_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in LOGGER_METHODS
        ):
            for sub in ast.walk(node):
                ids.add(id(sub))
    return ids


def test_no_string_literal_still_calls_the_assistant_the_admin_assistant():
    found = []
    for path in BACKEND.rglob("*.py"):
        parts = path.relative_to(BACKEND).parts
        if "tests" in parts or "migrations" in parts:
            continue
        tree = ast.parse(path.read_text())
        skip = _docstring_ids(tree) | _logger_arg_ids(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in skip
                and OLD_NAME.search(node.value)
            ):
                found.append(f"{path.relative_to(BACKEND)}:{node.lineno}: {node.value[:80]!r}")
    assert found == []
