"""Unit guard for backend/services/user_tool_views.py.

The view is fetched and marked stale on the dispatch path — a chat or
automation turn's own session, mid-turn — and on the credential-store path,
whose caller (``me.set_static_credential``) already holds a session. So every
function in the module takes the CALLER's ``db`` and never opens its own.

A public module (no leading underscore — it is the one entry point for the
view), so ``test_no_own_session_completeness.py``'s ``_*.py`` glob never sees
it; its name is still added to that file's guarded union alongside the
private modules. Two legs, like
``test_manifest_removals_no_own_session.py``: BEHAVIOURAL (the seam explodes
if called; the functions still work against a bare fake ``db``) and
STRUCTURAL (the shared AST detector).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

import backend
from backend.services import user_tool_views
from backend.services._session import override_session_factory
from backend.tests.fixtures.no_own_session import session_opening_violations

_MODULE_PATH = Path(backend.__file__).resolve().parent / "services" / "user_tool_views.py"

GUARDED_MODULE_NAMES = (_MODULE_PATH.name,)


class _ExplodingFactory:
    def __call__(self):
        raise AssertionError("user_tool_views must never open its own session")


class _FakeResult:
    rowcount = 1

    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one_or_none(self) -> object:
        return self._value


class _Nested:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeDb:
    def __init__(self, value: object = None) -> None:
        self._value = value
        self.executed = 0
        self.commits = 0

    async def execute(self, stmt: object):
        self.executed += 1
        return _FakeResult(self._value)

    def begin_nested(self):
        return _Nested()

    async def commit(self) -> None:
        self.commits += 1


@pytest.fixture(autouse=True)
def guard_session_seam():
    with override_session_factory(_ExplodingFactory()):  # type: ignore[arg-type]
        yield


@pytest.mark.asyncio
async def test_functions_run_on_the_callers_db():
    checked = datetime(2026, 9, 30, tzinfo=UTC)
    db = _FakeDb(checked)
    assert await user_tool_views.view_checked_at(db, uuid4(), uuid4()) == checked  # type: ignore[arg-type]
    await user_tool_views.mark_view_stale(db, uuid4(), uuid4())  # type: ignore[arg-type]
    await user_tool_views.delete_view(db, uuid4(), uuid4())  # type: ignore[arg-type]
    await user_tool_views.delete_views_for_server(db, uuid4())  # type: ignore[arg-type]
    assert db.executed == 4
    assert db.commits == 1  # mark_view_stale commits the caller's session


def test_module_never_imports_or_calls_a_session_opening_primitive():
    found = session_opening_violations(_MODULE_PATH)
    assert not found, (
        f"backend/services/user_tool_views.py has {found} — it must take the "
        "CALLER's db session and never open its own."
    )
