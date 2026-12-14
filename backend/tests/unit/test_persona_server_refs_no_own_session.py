"""Unit guard for backend/services/_persona_server_refs.py.

``shared_personas_attaching`` and ``shared_persona_counts`` run on the
CALLER's session — the MCP server listing and tool view
(``backend.services.mcp_servers``) already hold one — and must never open
their own. Dedicated single-module guard file, like
``test_manifest_removals_no_own_session.py``: a BEHAVIOURAL leg (the seam
explodes if called; the functions still work against a bare fake ``db``)
and a STRUCTURAL leg (the shared AST detector).
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

import backend
from backend.services._persona_server_refs import (
    shared_persona_counts,
    shared_personas_attaching,
)
from backend.services._session import override_session_factory
from backend.tests.fixtures.no_own_session import session_opening_violations

_MODULE_PATH = Path(backend.__file__).resolve().parent / "services" / "_persona_server_refs.py"

GUARDED_MODULE_NAMES = (_MODULE_PATH.name,)


class _ExplodingFactory:
    def __call__(self):
        raise AssertionError("_persona_server_refs must never open its own session")


class _FakeResult:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def all(self) -> list[tuple]:
        return self._rows


class _FakeDb:
    def __init__(self, *selects: list[tuple]) -> None:
        self._selects = list(selects)
        self.executed = 0

    async def execute(self, stmt: object):
        self.executed += 1
        return _FakeResult(self._selects.pop(0))


@pytest.fixture(autouse=True)
def guard_session_seam():
    with override_session_factory(_ExplodingFactory()):  # type: ignore[arg-type]
        yield


@pytest.mark.asyncio
async def test_attaching_runs_on_the_callers_db():
    every, subset = uuid4(), uuid4()
    db = _FakeDb([(every, "Every", None), (subset, "Subset", ["b", "gone"])])

    result = await shared_personas_attaching(db, uuid4(), ["a", "b"])  # type: ignore[arg-type]

    assert db.executed == 1
    assert [r.persona_id for r in result["a"]] == [every]
    assert [r.persona_id for r in result["b"]] == [every, subset]
    assert "gone" not in result


@pytest.mark.asyncio
async def test_counts_run_on_the_callers_db_and_empty_input_runs_no_query():
    server = uuid4()
    db = _FakeDb([(server, 2)])
    assert await shared_persona_counts(db, [server]) == {server: 2}  # type: ignore[arg-type]
    assert await shared_persona_counts(db, []) == {}  # type: ignore[arg-type]
    assert await shared_personas_attaching(db, uuid4(), []) == {}  # type: ignore[arg-type]
    assert db.executed == 1


def test_module_never_imports_or_calls_a_session_opening_primitive():
    found = session_opening_violations(_MODULE_PATH)
    assert not found, (
        f"backend/services/_persona_server_refs.py has {found} — it must take the "
        "CALLER's db session and never open its own."
    )
