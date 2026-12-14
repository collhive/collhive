"""Unit guard for backend/services/_manifest_removals.py.

``removed_tools_in_use`` runs on the CALLER's session — the admin refresh
(``mcp_servers.refresh_manifest``) and the background refresher's write
(``mcp_servers.write_refreshed_manifest``) each already hold one for the
manifest they are about to replace — and must never open its own.

Dedicated single-module guard file, like
``test_personal_skills_cascade_no_own_session.py`` (see
``test_tenant_config_urls_no_own_session.py``'s docstring for why a
dedicated file rather than a shared list). Two legs: BEHAVIOURAL (the seam
explodes if called; the function still works against a bare fake ``db``)
and STRUCTURAL (the shared AST detector), since a direct
``AsyncSessionLocal`` import would bypass the seam entirely.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

import backend
from backend.services._manifest_removals import removed_tools_in_use
from backend.services._session import override_session_factory
from backend.tests.fixtures.no_own_session import session_opening_violations

_MODULE_PATH = Path(backend.__file__).resolve().parent / "services" / "_manifest_removals.py"

GUARDED_MODULE_NAMES = (_MODULE_PATH.name,)


class _ExplodingFactory:
    def __call__(self):
        raise AssertionError("removed_tools_in_use must never open its own session")


class _FakeResult:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def all(self) -> list[tuple]:
        return self._rows


class _FakeDb:
    """Answers the two SELECTs in order: skill rows, then profile rows."""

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
async def test_runs_on_the_callers_db():
    skill_id, profile_id = uuid4(), uuid4()
    db = _FakeDb(
        [("gone", skill_id, "Shared Skill")],
        [("gone", profile_id, "Profile", "deny")],
    )

    result = await removed_tools_in_use(
        db,  # type: ignore[arg-type]
        uuid4(),
        {"tools": [{"name": "gone"}, {"name": "kept"}]},
        {"tools": [{"name": "kept"}]},
    )

    assert db.executed == 2
    [entry] = result
    assert entry.mcp_tool == "gone"
    assert [s.skill_id for s in entry.skills] == [skill_id]
    assert [(p.profile_id, p.effect) for p in entry.profiles] == [(profile_id, "deny")]


@pytest.mark.asyncio
async def test_first_fetch_and_nothing_removed_run_no_query():
    db = _FakeDb()
    assert await removed_tools_in_use(db, uuid4(), None, {"tools": []}) == []  # type: ignore[arg-type]
    same = {"tools": [{"name": "kept"}]}
    assert await removed_tools_in_use(db, uuid4(), same, same) == []  # type: ignore[arg-type]
    assert db.executed == 0


def test_module_never_imports_or_calls_a_session_opening_primitive():
    found = session_opening_violations(_MODULE_PATH)
    assert not found, (
        f"backend/services/_manifest_removals.py has {found} — it must take the "
        "CALLER's db session and never open its own."
    )
