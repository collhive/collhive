#!/usr/bin/env python3
"""Report Python files that reach the database outside the service layer.

`sqlalchemy` and `backend.db.models` may be imported only under:

  backend/services/   the service layer  — the one place queries are written
  backend/db/         models, session, migrations
  backend/bus/        the live bus's adapter: its Postgres
                      backend runs `pg_notify` through the caller's transaction or a
                      pooled statement of its own - the transport IS the database
  backend/tests/      exempt by design   — see below

**CI GATE.** `--strict` exits 1 on any violation and is wired into CI's
`lint` job. The pre-existing violators (89 at the start) were
migrated domain by domain — this script was deliberately report-only (always
exit 0) while the count fell, precisely so that turning on a failing build
early wouldn't make `--no-verify` routine. The count reached
zero, so the gate went live in the same slice. This
mirrors how `lint:duplication` was introduced report-only first.

Tests are exempt deliberately, not pragmatically. They must be able to query
directly to verify things no service interface exposes — that `messages.content`
is genuinely ciphertext, that an audit row carries the right actor, that a
cascade removed its children. The rule governs *runtime* ownership; tests are
not runtime.

Usage:
    python scripts/check-db-access.py            # report
    python scripts/check-db-access.py --strict   # exit 1 if any violation
    python scripts/check-db-access.py --quiet    # summary only
"""

from __future__ import annotations

import argparse
import ast
import subprocess
from pathlib import Path


def _repo_root() -> Path:
    """The root of the tree to scan — follows the INVOCATION, not the file.

    `Path(__file__).resolve().parent.parent` always resolves to the tree
    this script file lives in, regardless of the current working directory.
    Run the main checkout's copy of this script from inside a git worktree
    (or any other checkout) and that silently scans the WRONG tree — the
    reported count has nothing to do with the code actually under review, and
    nothing about the output says so (found running this exact script from a
    worktree, and nearly recording a wrong reading from it).

    `git rev-parse --show-toplevel` from the current working directory is
    the right notion of "the tree we're checking" — it follows wherever the
    script was invoked from. Falls back to the `__file__`-derived path when
    that fails (not a git checkout at all, or `git` isn't on PATH), so the
    script still works standalone.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        )
        return Path(result.stdout.strip()).resolve()
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return Path(__file__).resolve().parent.parent


REPO = _repo_root()

ALLOWED_PREFIXES = (
    "backend/services/",
    "backend/db/",
    "backend/bus/",
    "backend/tests/",
)

# A module is flagged if it imports any of these.
BANNED_ROOTS = ("sqlalchemy",)
BANNED_MODULES = ("backend.db.models", "backend.db.session")


def _is_banned(module: str | None) -> bool:
    if not module:
        return False
    if module.split(".")[0] in BANNED_ROOTS:
        return True
    return any(module == m or module.startswith(m + ".") for m in BANNED_MODULES)


def _is_type_checking_test(test: ast.expr) -> bool:
    """True for `if TYPE_CHECKING:` / `if typing.TYPE_CHECKING:` guards."""
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    if isinstance(test, ast.Attribute):
        return test.attr == "TYPE_CHECKING"
    return False


def _walk_runtime(node: ast.AST):
    """Like ast.walk, but skips the BODY of `if TYPE_CHECKING:` blocks.

    Imports under that guard never execute at runtime — they exist purely for
    type annotations, which is exactly what this rule is not about (it governs
    runtime ownership of database access). Only the guarded `body` is skipped:
    the `else` branch DOES run at runtime and is still scanned, so the guard
    cannot be used to smuggle a real import past the check.
    """
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.If) and _is_type_checking_test(child.test):
            for else_node in child.orelse:
                yield else_node
                yield from _walk_runtime(else_node)
            continue
        yield child
        yield from _walk_runtime(child)


def violations(path: Path) -> list[tuple[int, str]]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return []

    found: list[tuple[int, str]] = []
    for node in _walk_runtime(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_banned(alias.name):
                    found.append((node.lineno, f"import {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            # Relative imports carry no module path we can judge; skip them.
            if node.level:
                continue
            if _is_banned(node.module):
                names = ", ".join(a.name for a in node.names)
                found.append((node.lineno, f"from {node.module} import {names}"))
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--strict", action="store_true", help="exit 1 on any violation")
    ap.add_argument("--quiet", action="store_true", help="summary only")
    args = ap.parse_args()

    # Always printed, even under --quiet: this is the fix for the worktree
    # bug documented on _repo_root() above — a wrong tree must be visible in
    # the output, not just correct in code that nobody's eyeballing.
    print(f"Scanning root: {REPO}")

    offenders: dict[str, list[tuple[int, str]]] = {}
    for path in sorted((REPO / "backend").rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        if rel.startswith(ALLOWED_PREFIXES):
            continue
        if found := violations(path):
            offenders[rel] = found

    if not args.quiet:
        by_dir: dict[str, int] = {}
        for rel in offenders:
            by_dir[rel.rsplit("/", 1)[0]] = by_dir.get(rel.rsplit("/", 1)[0], 0) + 1
        for directory, count in sorted(by_dir.items(), key=lambda kv: -kv[1]):
            print(f"  {count:3d}  {directory}")
        if offenders:
            print()
        for rel, found in offenders.items():
            for lineno, statement in found:
                print(f"{rel}:{lineno}: {statement}")

    total = len(offenders)
    print(f"\n{total} file(s) import sqlalchemy or backend.db.* outside the service layer.")
    print("Allowed: " + ", ".join(ALLOWED_PREFIXES))

    if total:
        print("\nCI's `lint` job runs this with --strict and fails the build on any count > 0.")
        print("New code must not add to this list — see docs/claude-roles/CLAUDE-CODER.md.")

    if args.strict and total:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
