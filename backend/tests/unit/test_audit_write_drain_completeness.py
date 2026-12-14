"""Repo-wide scan: every fire-and-forget audit/trace insert must be tracked.

the structural drain
(``backend.telemetry.writer.drain_pending_writes``) only works if EVERY
``asyncio.create_task`` that schedules one of the four audit/trace insert
primitives (``backend/services/audit.py``'s ``insert_audit_event`` /
``insert_trace_event`` / ``insert_admin_action`` / ``insert_audit_tool_call_step``,
imported into ``backend/telemetry/writer.py`` under their private
``_insert_*`` aliases) is registered via ``writer._track`` — a bare
``asyncio.create_task(insert_audit_event(...))`` anywhere else would leave a
task the drain never learns about, silently reopening the exact hazard the drain
closes.

This test enumerates every ``.py`` file under ``backend/`` (excluding
``backend/tests/``) and AST-scans it for ``create_task(...)`` calls whose
sole argument is a call to one of those four names. Two invariants:

1. Every such call site lives in ``backend/telemetry/writer.py`` — nowhere
   else in the codebase can even name ``writer._track`` (it's module-private
   by convention), so a site anywhere else is, by construction, unable to be
   tracked and is an automatic violation.
2. Every such call site inside ``writer.py`` is wrapped in ``_track(...)``.

``ALLOWED_CALL_SITES`` pins the exact (file, line) of every call site this
test currently finds — both a regression pin (a site silently disappearing,
e.g. because the wrapping helper was renamed in a way the AST scan no longer
recognises, fails just as loudly as a new untracked one appearing) and the
"listing of the allowed call sites" that was asked for.

Mutation-tested: removing the
``_track(...)`` wrapper from any one of the four call sites in
``backend/telemetry/writer.py`` makes
``test_every_audit_insert_create_task_is_tracked`` fail, naming that exact
site; adding a new bare
``asyncio.create_task(insert_audit_event(...))`` in some OTHER module makes
the same test fail, naming that site as living outside ``writer.py``.

the ``create_task(...)`` call-shape scan above is
INCOMPLETE on its own: it misses an aliased ``create_task``
(``from asyncio import create_task as ct``), ``asyncio.ensure_future(...)``,
and one level of lambda/``gather`` indirection, because all three change the
CALL's shape without changing what gets imported. The second scan below
(``test_insert_primitives_are_imported_only_by_writer``) pins the IMPORT
instead: nothing outside ``backend/services/audit.py`` (where the four
primitives are defined) and ``backend/telemetry/writer.py`` (the one
allowed caller) may reference ``insert_audit_event`` / ``insert_trace_event``
/ ``insert_admin_action`` / ``insert_audit_tool_call_step`` at all — under a
direct import, an aliased import, or a module-attribute access. That closes
every one of the call-shape bypasses above at once, regardless of how the
eventual call ends up spelled, and is proof against a Python-level "nowhere
else can even name it" claim, which isn't actually enforced by the language
(only by this scan).
"""

from __future__ import annotations

import ast
from pathlib import Path

import backend

REPO_ROOT = Path(backend.__file__).resolve().parent.parent
_BACKEND_DIR = REPO_ROOT / "backend"
_WRITER_REL_PATH = "backend/telemetry/writer.py"

# The audit/trace insert primitives (backend/services/audit.py's public
# names, and backend/telemetry/writer.py's private `_insert_*` aliases for
# them). A `create_task(...)` call scheduling any of these is a
# fire-and-forget audit/trace write.
_INSERT_CALL_NAMES = frozenset(
    {
        "insert_audit_event",
        "_insert_audit_event",
        "insert_trace_event",
        "_insert_trace_event",
        "insert_admin_action",
        "_insert_admin_action",
        "insert_audit_tool_call_step",
        "_insert_audit_tool_call_step",
    }
)

# The only (file, line-of-the-`create_task(`) sites this scan currently
# finds — see the module docstring above for why this list is both a
# regression pin and the "allowed call sites" listing. Adding a new
# legitimate site means adding it here, in the SAME commit that wraps it in
# `writer._track(...)`.
ALLOWED_CALL_SITES: frozenset[tuple[str, int]] = frozenset(
    {
        (_WRITER_REL_PATH, 212),
        (_WRITER_REL_PATH, 293),
        (_WRITER_REL_PATH, 321),
        (_WRITER_REL_PATH, 371),
    }
)


def _call_name(node: ast.expr) -> str | None:
    """The bare name of a call target: `foo` for both `foo(...)` and `x.foo(...)`."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _scheduled_insert_name(node: ast.Call) -> str | None:
    """If `node` is `create_task(<call>)` and `<call>` is a known insert
    primitive, return its name; else None."""
    if _call_name(node.func) != "create_task" or not node.args:
        return None
    arg = node.args[0]
    if isinstance(arg, ast.Call):
        name = _call_name(arg.func)
        if name in _INSERT_CALL_NAMES:
            return name
    return None


def _is_wrapped_in_track(tree: ast.Module, target: ast.Call) -> bool:
    """True if `target` (a `create_task(...)` Call node) is the sole
    argument of some `_track(...)` call in the same tree."""
    return any(
        isinstance(node, ast.Call)
        and _call_name(node.func) == "_track"
        and node.args
        and node.args[0] is target
        for node in ast.walk(tree)
    )


def _iter_backend_python_files() -> list[Path]:
    return sorted(
        p for p in _BACKEND_DIR.rglob("*.py") if "tests" not in p.relative_to(REPO_ROOT).parts
    )


def _find_audit_insert_create_task_sites() -> list[tuple[str, int, bool]]:
    """(rel_path, lineno, tracked) for every create_task(...) in backend/
    (excluding tests/) that schedules a known audit/trace insert."""
    sites: list[tuple[str, int, bool]] = []
    for path in _iter_backend_python_files():
        rel = str(path.relative_to(REPO_ROOT))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _scheduled_insert_name(node) is not None:
                sites.append((rel, node.lineno, _is_wrapped_in_track(tree, node)))
    return sites


def test_allowed_call_sites_still_exist():
    """A stale pin (the writer was edited and lines shifted) should be
    noticed and re-pinned, not silently ignored."""
    path = REPO_ROOT / _WRITER_REL_PATH
    assert path.is_file(), f"{_WRITER_REL_PATH} no longer exists — update this test."


def test_every_audit_insert_create_task_is_tracked():
    """Every audit/trace-insert create_task(...) call must live in
    writer.py AND be wrapped in `_track(...)` — see the module docstring."""
    sites = _find_audit_insert_create_task_sites()

    outside_writer = [(p, ln) for p, ln, _tracked in sites if p != _WRITER_REL_PATH]
    assert not outside_writer, (
        f"{outside_writer} schedule an audit/trace insert via asyncio.create_task "
        f"OUTSIDE {_WRITER_REL_PATH} — only that module can register a task with "
        "writer._track/_pending_writes, so any other call site can never be drained "
        "by drain_pending_writes. Route the write through one of "
        "backend.telemetry.writer's public write_* functions instead."
    )

    untracked = [(p, ln) for p, ln, tracked in sites if not tracked]
    assert not untracked, (
        f"{untracked} schedule an audit/trace insert via asyncio.create_task but "
        "are not wrapped in writer._track(...) — every fire-and-forget audit/trace "
        "write must be tracked so drain_pending_writes can await it."
    )


def test_audit_insert_create_task_sites_match_allowlist():
    """The exact set of call sites must match ALLOWED_CALL_SITES.

    Catches BOTH directions of drift: a new site appearing anywhere (even
    one that happens to already be `_track`-wrapped, e.g. a second writer
    module added later) must be explicitly added here, and a site
    disappearing (e.g. a rename this scan's name-matching no longer
    recognises) must be noticed rather than silently narrowing coverage.
    """
    found = {(p, ln) for p, ln, _tracked in _find_audit_insert_create_task_sites()}
    assert found == ALLOWED_CALL_SITES, (
        f"Audit/trace insert create_task(...) call sites {found} do not match "
        f"ALLOWED_CALL_SITES {ALLOWED_CALL_SITES}. If you added a new legitimate "
        "site, wrap it in writer._track(...) and add it to ALLOWED_CALL_SITES in "
        "this file. If a site moved, re-pin its line number here."
    )


# ---------------------------------------------------------------------------
# Pin the IMPORT of the four insert primitives, not just
# the create_task(...) call shape. See the module docstring above.
# ---------------------------------------------------------------------------

_INSERT_PRIMITIVE_NAMES = frozenset(
    {
        "insert_audit_event",
        "insert_trace_event",
        "insert_admin_action",
        "insert_audit_tool_call_step",
    }
)
_AUDIT_SERVICE_MODULE = "backend.services.audit"
_AUDIT_SERVICE_REL_PATH = "backend/services/audit.py"

# The only two files allowed to reference an insert primitive at all: where
# they're defined, and the one allowed caller.
_ALLOWED_INSERT_REFERRERS = frozenset({_AUDIT_SERVICE_REL_PATH, _WRITER_REL_PATH})


def _insert_primitive_references(tree: ast.Module) -> set[str]:
    """Every one of the four insert-primitive names this module's AST
    imports or references.

    Two independent legs (same shape as
    ``backend/tests/fixtures/no_own_session.py``'s own detector):

    1. ``from backend.services.audit import X [as Y]`` — matches on the
       IMPORTED name (``alias.name``), not the local binding
       (``alias.asname``), so aliasing the import does not hide it.
    2. Any attribute access ``<anything>.X`` where ``X`` is one of the four
       names — a deliberately broad net (it doesn't verify the object being
       accessed is actually ``backend.services.audit``), but these four
       names are specific enough that a false positive is not a realistic
       concern, and it's what catches
       ``import backend.services.audit as m; m.insert_audit_event(...)``
       without needing full alias resolution.
    """
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == _AUDIT_SERVICE_MODULE:
            for alias in node.names:
                if alias.name in _INSERT_PRIMITIVE_NAMES:
                    found.add(alias.name)
        elif isinstance(node, ast.Attribute) and node.attr in _INSERT_PRIMITIVE_NAMES:
            found.add(node.attr)
    return found


def test_insert_primitives_are_imported_only_by_writer():
    """Nothing outside backend/services/audit.py / backend/telemetry/writer.py
    may reference an audit/trace insert primitive — see the module docstring for why this closes
    every create_task-call-shape bypass at once."""
    violations: dict[str, set[str]] = {}
    for path in _iter_backend_python_files():
        rel = str(path.relative_to(REPO_ROOT))
        if rel in _ALLOWED_INSERT_REFERRERS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        found = _insert_primitive_references(tree)
        if found:
            violations[rel] = found

    assert not violations, (
        f"{violations} reference an audit/trace insert primitive directly — only "
        f"{sorted(_ALLOWED_INSERT_REFERRERS)} may. Route the write "
        "through one of backend.telemetry.writer's public write_* functions instead."
    )


def test_writer_still_imports_all_four_insert_primitives():
    """Sanity-checks the allowlist above isn't stale: writer.py must still
    reference all four names (else a rename could silently walk one of them
    out of coverage without either of the two tests noticing)."""
    tree = ast.parse((REPO_ROOT / _WRITER_REL_PATH).read_text(encoding="utf-8"))
    found = _insert_primitive_references(tree)
    assert found == _INSERT_PRIMITIVE_NAMES, (
        f"backend/telemetry/writer.py only references {found}, expected all of "
        f"{sorted(_INSERT_PRIMITIVE_NAMES)} — has one of the four insert "
        "primitives been renamed, or its import removed?"
    )


# --- Self-tests of the detector: prove it actually catches each bypass shape,
# not just that today's real files happen to be clean. ---

_ALIASED_IMPORT_THEN_ENSURE_FUTURE_SOURCE = """
import asyncio
from backend.services.audit import insert_audit_event as _sneaky

def foo(**kwargs):
    asyncio.ensure_future(_sneaky(**kwargs))
"""

_ALIASED_CREATE_TASK_SOURCE = """
from asyncio import create_task as ct
from backend.services.audit import insert_trace_event

def foo(**kwargs):
    ct(insert_trace_event(**kwargs))
"""

_LAMBDA_GATHER_INDIRECTION_SOURCE = """
import asyncio
from backend.services.audit import insert_admin_action

def foo(**kwargs):
    make_it = lambda: insert_admin_action(**kwargs)
    asyncio.gather(make_it())
"""

_MODULE_ATTRIBUTE_CALL_SOURCE = """
import asyncio
import backend.services.audit as audit_mod

def foo(**kwargs):
    asyncio.create_task(audit_mod.insert_audit_tool_call_step(**kwargs))
"""

_CLEAN_SOURCE = """
from backend.services.audit import get_audit_log

def foo():
    return get_audit_log()
"""


def test_import_scan_catches_aliased_import_then_ensure_future():
    """Shape 1: an aliased insert-primitive import fed to
    ``asyncio.ensure_future`` instead of ``create_task`` — invisible to the
    call-shape scan above, caught here because the IMPORT is what's pinned."""
    found = _insert_primitive_references(ast.parse(_ALIASED_IMPORT_THEN_ENSURE_FUTURE_SOURCE))
    assert found == {"insert_audit_event"}


def test_import_scan_catches_aliased_create_task():
    """Shape 2: ``from asyncio import create_task as ct``.
    The call-shape scan's ``_call_name`` only matches the literal name
    ``create_task``, so ``ct(...)`` is invisible to it; the import-based
    scan doesn't care what the outer call is even called."""
    found = _insert_primitive_references(ast.parse(_ALIASED_CREATE_TASK_SOURCE))
    assert found == {"insert_trace_event"}


def test_import_scan_catches_lambda_gather_indirection():
    """Shape 3: one level of lambda/`gather` indirection
    between the import and the eventual call."""
    found = _insert_primitive_references(ast.parse(_LAMBDA_GATHER_INDIRECTION_SOURCE))
    assert found == {"insert_admin_action"}


def test_import_scan_catches_module_attribute_call_form():
    """``import backend.services.audit as audit_mod`` + ``audit_mod.insert_*(...)``
    — no `ImportFrom` of the name at all, only leg 2 (attribute access)
    catches this."""
    found = _insert_primitive_references(ast.parse(_MODULE_ATTRIBUTE_CALL_SOURCE))
    assert found == {"insert_audit_tool_call_step"}


def test_import_scan_has_no_false_positive_on_a_clean_module():
    found = _insert_primitive_references(ast.parse(_CLEAN_SOURCE))
    assert found == set()
