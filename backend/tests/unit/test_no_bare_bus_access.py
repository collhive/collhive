"""Nothing outside ``backend/bus/`` reaches the live bus's transport directly
(the bus sits behind one interface).

The bus is Postgres LISTEN/NOTIFY today and may be something else tomorrow; that
swap is one new backend file only while no caller spells the transport. This test
scans every ``.py`` under ``backend/`` (tests excluded) outside ``backend/bus/``
and fails, by file and line, on:

- any name or attribute called ``pg_notify`` (``sa.func.pg_notify(...)``), and a
  string constant containing it (any case);
- a string that IS a statement: ``LISTEN`` / ``NOTIFY`` / ``UNLISTEN`` (any case)
  at its start or after a ``;`` - a docstring may name the mechanism, a
  statement may not;
- a call to, or the string name of, ``add_listener`` / ``remove_listener``
  (asyncpg's LISTEN API: ``getattr(conn, "add_listener")`` is one too).

Importing the driver is the import-linter contract's job (``.importlinter``,
"only backend.bus.postgres imports asyncpg"). Hermetic: pure AST parsing. The
scan itself is checked against snippets of every forbidden shape, so a loosened
rule is caught here and not by a quiet pass.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BACKEND_ROOT = _REPO_ROOT / "backend"
_EXCLUDED_DIR_NAMES = {"tests", "__pycache__"}
_BUS_DIR = _BACKEND_ROOT / "bus"

_SQL_STATEMENT = re.compile(r"(?:^|;)\s*(?:LISTEN|NOTIFY|UNLISTEN)\b", re.IGNORECASE)
_PG_NOTIFY = re.compile(r"pg_notify", re.IGNORECASE)
_LISTENER_NAMES = {"add_listener", "remove_listener"}


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """The ``id`` of every docstring ``Constant`` (module, class, function)."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def scan_source(source: str) -> list[tuple[int, str]]:
    """(line, why) for every forbidden construct in *source*."""
    tree = ast.parse(source)
    docstrings = _docstring_nodes(tree)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
        ):
            if _PG_NOTIFY.search(node.value):
                found.append((node.lineno, "a string naming pg_notify"))
            elif _SQL_STATEMENT.search(node.value):
                found.append((node.lineno, "a string that is a NOTIFY/LISTEN statement"))
            elif node.value in _LISTENER_NAMES:
                found.append((node.lineno, f"the string {node.value!r}"))
        elif isinstance(node, ast.Attribute | ast.Name):
            name = node.attr if isinstance(node, ast.Attribute) else node.id
            if name.lower() == "pg_notify":
                found.append((node.lineno, "a name or attribute pg_notify"))
            elif name in _LISTENER_NAMES:
                found.append((node.lineno, f"a reference to {name}"))
    return found


def _outside_the_bus() -> list[Path]:
    paths = []
    for path in sorted(_BACKEND_ROOT.rglob("*.py")):
        rel_parts = path.relative_to(_BACKEND_ROOT).parts
        if any(part in _EXCLUDED_DIR_NAMES for part in rel_parts):
            continue
        if _BUS_DIR in path.parents:
            continue
        paths.append(path)
    return paths


def test_nothing_outside_backend_bus_reaches_the_transport():
    violations = []
    for path in _outside_the_bus():
        for lineno, why in scan_source(path.read_text(encoding="utf-8")):
            violations.append(
                f"{path.relative_to(_REPO_ROOT).as_posix()}:{lineno} -- {why}; the live bus is "
                "reached only through backend.bus"
            )
    assert not violations, "\n".join(violations)


def test_the_scan_is_not_vacuous():
    assert len(_outside_the_bus()) > 100
    assert (_BUS_DIR / "postgres.py").exists()
    # ... and it does see the one place that legitimately has all of it.
    assert scan_source((_BUS_DIR / "postgres.py").read_text(encoding="utf-8"))


def test_the_scan_catches_every_forbidden_shape():
    cases = {
        "db.execute(text('SELECT pg_notify(:c, :p)'))": "pg_notify",
        "db.execute(text(\"SELECT PG_NOTIFY('a', 'b')\"))": "pg_notify",
        "db.execute(sa.func.pg_notify(chan, payload))": "pg_notify",
        "db.execute(func.pg_notify(chan, payload))": "pg_notify",
        "pg_notify = 1": "pg_notify",
        "await conn.execute('NOTIFY chan')": "NOTIFY/LISTEN",
        "await conn.execute('LISTEN chan')": "NOTIFY/LISTEN",
        "await conn.execute('UNLISTEN chan')": "NOTIFY/LISTEN",
        "text('listen chan')": "NOTIFY/LISTEN",
        "text('notify chan, 1')": "NOTIFY/LISTEN",
        "text('  Listen chan')": "NOTIFY/LISTEN",
        "text('select 1; listen chan')": "NOTIFY/LISTEN",
        "await conn.add_listener('c', cb)": "add_listener",
        "await conn.remove_listener('c', cb)": "remove_listener",
        "add_listener('c', cb)": "add_listener",
        "fn = getattr(conn, 'add_listener')": "add_listener",
        "fn = getattr(conn, 'remove_listener')": "remove_listener",
        "fn = conn.add_listener": "add_listener",
        "x = f'NOTIFY {channel}'": "NOTIFY/LISTEN",
    }
    for source, expect in cases.items():
        found = scan_source(source)
        assert found, f"not caught: {source}"
        assert any(expect in why for _line, why in found), (source, found)


def test_the_scan_lets_docstrings_and_prose_through():
    clean = '''
"""Module doc: uses LISTEN / NOTIFY under the hood."""


def f():
    """Docs may say pg_notify and LISTEN."""
    listener = 1  # a variable named listener is not a call
    return "we listen for events"  # prose is not a statement
    note = "please notify the owner"  # nor is this
    return note, "select 1"
'''
    assert scan_source(clean) == []
