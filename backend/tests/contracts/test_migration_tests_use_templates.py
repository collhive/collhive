"""Guard: a migration test starts from ``migrated_db("<rev>")``, a copy of a
template database at that revision, and never replays the history itself.

Before templates each test did ``DROP SCHEMA public CASCADE``, replayed every migration up to the
one before its own, ran a second of checks, then replayed everything again: 18 minutes of the
pre-push hook, growing with every migration. Nothing but a test run noticed when a new
migration test copied an old one, so this scans the contract tests' source and fails, naming
the file, the line and the fix, on:

* ``DROP SCHEMA`` / ``CREATE SCHEMA``, ``_reset_schema`` or ``_setup_migrations`` (the old
  helpers, now gone),
* an alembic ``Config(`` built by hand (take ``db.cfg`` from the fixture),
* any mention of ``empty_db`` / ``empty_database`` (a from-empty replay, however it is
  requested), and, found in the syntax tree so multi-line and keyword calls count, a
  ``downgrade(...)`` with ``"base"`` or a ``migrated_db(...)`` with ``"0001"`` / ``"base"``
  as any argument.

Only the one full empty -> head -> base round trip (``FROM_EMPTY_ALLOWED``) may do these.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

CONTRACTS = Path(__file__).parent
# The one test that takes the real path a fresh install and a full downgrade take.
FROM_EMPTY_ALLOWED = {
    ("test_migrations_part1.py", "test_migrations_apply_to_fresh_database_and_back_down_to_nothing")
}
FORBIDDEN = {
    r"DROP\s+SCHEMA": "drops the schema",
    r"CREATE\s+SCHEMA": "recreates the schema",
    r"\b_reset_schema\b": "uses the retired schema-reset helper",
    r"\b_setup_migrations\b": "uses the retired replay-to-head helper",
    r"\bConfig\(": "builds its own alembic config (use `db.cfg` from the fixture)",
    # Any mention, so `usefixtures("empty_db")` and `getfixturevalue("empty_db")` count too.
    r"\b(empty_db|empty_database)\b": "starts from an empty database (a from-empty replay)",
}
FIX = 'start from `migrated_db("<rev>")` (backend/tests/fixtures/migration_templates.py)'


def _allowed_lines(source: str, filename: str) -> set[int]:
    """The lines of the one test that may start from nothing."""
    lines: set[int] = set()
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and (filename, node.name) in FROM_EMPTY_ALLOWED
        ):
            lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    return lines


# Calls that replay the whole history, found in the syntax tree so a call split over several
# lines, or one that passes the revision by keyword, cannot slip past a line regex.
FROM_NOTHING_CALLS = {"downgrade": {"base"}, "migrated_db": {"0001", "base"}}


def _from_nothing_calls(source: str) -> list[tuple[int, str]]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        bad = FROM_NOTHING_CALLS.get(name)
        values = [*node.args, *(k.value for k in node.keywords)]
        for value in values:
            if bad and isinstance(value, ast.Constant) and value.value in bad:
                found.append((node.lineno, f"{name}(... {value.value!r} ...)"))
    return found


def violations(source: str, filename: str) -> list[str]:
    found = []
    allowed = _allowed_lines(source, filename)
    for number, call in _from_nothing_calls(source):
        if number not in allowed:
            found.append(f"{filename}:{number}: {call} replays the whole history; {FIX}")
    for number, line in enumerate(source.splitlines(), 1):
        if number in allowed:
            continue
        code = line.split("#", 1)[0]
        for pattern, why in FORBIDDEN.items():
            if re.search(pattern, code, re.IGNORECASE if "SCHEMA" in pattern else 0):
                found.append(f"{filename}:{number}: {why}; {FIX}")
    return found


# Not migration tests: conftest.py, this file, and the logging test (it only runs `alembic
# current` to see what env.py does to the host's loggers).
NOT_MIGRATION_TESTS = {"conftest.py", Path(__file__).name, "test_alembic_leaves_loggers_alone.py"}


def _contract_files() -> list[Path]:
    return sorted(p for p in CONTRACTS.glob("*.py") if p.name not in NOT_MIGRATION_TESTS)


@pytest.mark.parametrize("path", _contract_files(), ids=lambda p: p.name)
def test_no_contract_test_replays_the_migrations_itself(path):
    assert violations(path.read_text(), path.name) == []


@pytest.mark.parametrize(
    "source",
    [
        'conn.execute(T("DROP SCHEMA public CASCADE"))',
        "conn.execute(text('drop schema public cascade'))",
        "_reset_schema()",
        "engine = _setup_migrations()",
        'cfg = Config("alembic.ini")',
        "def test_x(empty_db):\n    pass",
        '@pytest.mark.usefixtures("empty_db")\ndef test_x():\n    pass',
        'def test_x(request):\n    request.getfixturevalue("empty_db")',
        "with migration_templates.empty_database(a, b) as db:\n    pass",
        'command.downgrade(db.cfg, "base")',
        'command.downgrade(\n    db.cfg,\n    "base",\n)',
        'command.downgrade(cfg, revision="base")',
        'db = migrated_db(revision="0001")',
        'db = migrated_db(\n    "base"\n)',
        "command.downgrade(cfg, 'base')",
        'db = migrated_db("0001")',
    ],
)
def test_the_guard_catches_each_old_pattern(source):
    assert violations(source, "test_migration_9999_x.py")


def test_the_guard_lets_the_fixture_and_the_one_round_trip_through():
    assert not violations('def test_x(migrated_db):\n    db = migrated_db("0181")\n', "t.py")
    name, test = next(iter(FROM_EMPTY_ALLOWED))
    assert not violations(f"def {test}(empty_db):\n    pass\n", name)
