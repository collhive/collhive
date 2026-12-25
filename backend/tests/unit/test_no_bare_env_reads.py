"""Statically enforce that
every `os.environ.get(...)` / `os.getenv(...)` / `os.environ[...]` read in
`backend/` (outside `backend/tests/`) goes through one of
`backend.constants`'s `env_str`/`env_int`/`env_float`/`env_bool` helpers
(or a small, individually-justified exception below), not just the sites
a given change happened to touch.

Why this exists, not just the per-var lambda probes in
`test_compose_env_passthrough.py`: half of those lambdas (CONFIRMED
by mutation) re-implemented `env_str`'s/`env_bool`'s own call
shape rather than exercising a real production call site — reverting
`backend/main.py`'s CORS read to a bare `os.environ.get(...)` left every
compose-passthrough test green, because nothing in that file's registry
actually executed the mutated line. A static, whole-tree scan closes that
gap for every present AND future site: a new bare read anywhere in
`backend/` fails this test immediately, by file and line, unless it's in
the allowlist below with its own one-line justification.

Every allowlist entry is one of exactly two shapes (see CLAUDE.md's
Constants Convention):
  - a validated closed-set enum, where an explicit '' is REJECTED with a
    clear message naming every valid value, never silently defaulted
    (PROCESS_ROLE, WORKER_ROLES, BLOB_STORE, BUS_BACKEND);
  - a deliberately MEANINGFUL-empty value, where an explicit '' must NOT
    resolve to the same thing as unset (CORS_ALLOW_ORIGINS, the
    DEV_AUTH_TOKEN read inside `dev_auth_token()`);
  - or a read that isn't one of this app's own ENV_/DEFAULT_ config vars
    at all and carries no empty-vs-unset distinction worth making (the
    deprecated-var presence check, PATH's process-inheritance fallback);
  - or the helpers' own primitive implementation (`env_str` itself has to
    call `os.environ.get` somewhere).

Hermetic — pure AST parsing, no imports of the scanned modules, no
database.
"""

from __future__ import annotations

import ast
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BACKEND_ROOT = _REPO_ROOT / "backend"

# Directories under backend/ this scan skips entirely.
_EXCLUDED_DIR_NAMES = {"tests", "__pycache__"}
# The one path skipped by its place, not by a name: `backend/service_runtime` is the shims copied
# into service images. They run inside a sandbox, import nothing from CollHive (so no `env_*`
# helper exists there) and read the variables the runner sets for the call (`COLLHIVE_STREAM`).
_EXCLUDED_PATHS = ("service_runtime",)

# (path relative to repo root, posix-style, 1-based line number) -> a
# one-line reason. Keep this list SHORT — a new entry needs a real
# justification, not just "the test complained."
_ALLOWLIST: dict[tuple[str, int], str] = {
    ("backend/constants.py", 55): (
        "env_str's OWN primitive read -- this IS the helper, not a caller of it"
    ),
    ("backend/constants.py", 203): (
        "dev_auth_token(): an explicitly-blanked DEV_AUTH_TOKEN must never resolve to the "
        "well-known 'dev' default -- meaningful empty, not unset"
    ),
    ("backend/process_role.py", 197): (
        "PROCESS_ROLE is a validated closed-set enum -- an explicit '' is rejected with a "
        "clear message naming every valid value, not silently defaulted"
    ),
    ("backend/process_role.py", 213): (
        "WORKER_ROLES is a validated closed-set enum -- an explicit '' resolves to an empty "
        "role set, caught by the 'worker with no roles' check, not silently defaulted"
    ),
    ("backend/storage/__init__.py", 191): (
        "BLOB_STORE is a validated closed-set enum -- an explicit '' is rejected with a clear "
        "message naming every valid value, not silently defaulted"
    ),
    ("backend/bus/protocol.py", 99): (
        "BUS_BACKEND is a validated closed-set enum -- an explicit '' is rejected with a clear "
        "message naming every valid value, not silently defaulted"
    ),
    ("backend/main.py", 633): (
        "_resolve_cors_origins: CORS_ALLOW_ORIGINS='' is a deliberate, documented empty "
        "allow-list -- meaningful empty, must NOT widen to "
        "DEFAULT_CORS_ALLOW_ORIGINS the way 'unset' would"
    ),
    ("backend/api_wrappers/cli_transport.py", 130): (
        "PATH is inherited process environment, not one of this app's own ENV_/DEFAULT_ "
        "config vars -- absent-only fallback matches standard subprocess-env-inheritance "
        "practice; nothing in this repo's deployment story passes PATH through a "
        "${PATH:-}-shaped substitution"
    ),
}


def _is_os_environ_get_or_getenv(node: ast.Call) -> bool:
    func = node.func
    if not isinstance(func, ast.Attribute):
        return False
    # os.environ.get(...)
    if (
        func.attr == "get"
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "environ"
        and isinstance(func.value.value, ast.Name)
        and func.value.value.id == "os"
    ):
        return True
    # os.getenv(...)
    if func.attr == "getenv" and isinstance(func.value, ast.Name) and func.value.id == "os":
        return True
    return False


def _is_os_environ_subscript(node: ast.Subscript) -> bool:
    value = node.value
    return (
        isinstance(value, ast.Attribute)
        and value.attr == "environ"
        and isinstance(value.value, ast.Name)
        and value.value.id == "os"
    )


class _BareEnvReadVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.hits: list[int] = []

    def visit_Call(self, node: ast.Call) -> None:
        if _is_os_environ_get_or_getenv(node):
            self.hits.append(node.lineno)
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if _is_os_environ_subscript(node):
            self.hits.append(node.lineno)
        self.generic_visit(node)


def _scan_file(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(), filename=str(path))
    visitor = _BareEnvReadVisitor()
    visitor.visit(tree)
    return visitor.hits


def _iter_backend_py_files():
    for path in sorted(_BACKEND_ROOT.rglob("*.py")):
        parts = path.relative_to(_BACKEND_ROOT).parts
        if any(part in _EXCLUDED_DIR_NAMES for part in parts) or parts[0] in _EXCLUDED_PATHS:
            continue
        yield path


def test_no_unjustified_bare_env_reads():
    violations: list[str] = []
    seen_allowlist_keys: set[tuple[str, int]] = set()

    for path in _iter_backend_py_files():
        rel = path.relative_to(_REPO_ROOT).as_posix()
        for lineno in _scan_file(path):
            key = (rel, lineno)
            if key in _ALLOWLIST:
                seen_allowlist_keys.add(key)
                continue
            violations.append(
                f"{rel}:{lineno} -- bare os.environ.get/os.getenv/os.environ[...] read; "
                f"route it through backend.constants's env_str/env_int/env_float/env_bool, "
                f"or add a justified entry to this test's _ALLOWLIST"
            )

    assert not violations, "Found unjustified bare env reads:\n" + "\n".join(violations)

    stale = set(_ALLOWLIST) - seen_allowlist_keys
    assert not stale, (
        f"_ALLOWLIST entries no longer match a real bare env read (moved/removed?): "
        f"{sorted(stale)} -- update the line number or delete the stale entry"
    )
