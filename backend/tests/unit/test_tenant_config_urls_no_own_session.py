"""Unit tests for backend/services/_tenant_config_urls.py.

Characterizes the module's central contract, stated in its own docstring:
``get_public_url``/``get_frontend_url`` take the CALLER's ``db`` and never
open one of their own. This has TWO independent legs, matching the sibling
``test_dispatch_path_no_own_session.py``'s own rationale (an aliased import
or a direct ``AsyncSessionLocal`` import would defeat a behavioural check
alone):

1. BEHAVIOURAL — install a session factory that raises the moment it is
   called, then show both functions still work end-to-end using nothing but
   a fake ``db`` object handed to them directly. If either function ever
   grew a ``session()`` call of its own, this factory would fire and the
   test would fail loudly. This catches a call through the seam, but NOT a
   direct ``from backend.db.session import AsyncSessionLocal`` added to
   ``_tenant_config_urls.py`` — such an import bypasses the seam entirely,
   so the exploding factory never fires and this leg alone would keep
   passing.

2. STRUCTURAL — the shared AST-based detector in
   ``backend/tests/fixtures/no_own_session.py``
   (``session_opening_violations``, self-tests in
   ``test_no_own_session_detector.py``), run directly against
   ``backend/services/_tenant_config_urls.py`` here rather than by adding
   this module to a sibling guard's ``GUARDED_MODULE_NAMES`` list (a shared
   guard file's module list is exactly the kind of line three concurrent
   #   Slices would collide on editing; importing the shared
   detector function has no such collision surface). This leg is what
   catches the direct-import case the behavioural leg misses.

Also pins the exact pre-move behaviour (stripped/trailing-slash-removed
values, the ``frontend_url`` NULL -> ``public_url`` fallback, and the
``RuntimeError`` on a NULL ``public_url``) — unchanged from the former
root-level ``backend/tenant_config.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import backend
from backend.services._session import override_session_factory
from backend.services._tenant_config_urls import get_frontend_url, get_public_url
from backend.tests.fixtures.no_own_session import session_opening_violations

_MODULE_PATH = Path(backend.__file__).resolve().parent / "services" / "_tenant_config_urls.py"

GUARDED_MODULE_NAMES = (_MODULE_PATH.name,)


class _ExplodingFactory:
    """Stands in for the real session factory — calling it is a test failure."""

    def __call__(self):
        raise AssertionError(
            "get_public_url/get_frontend_url must never open their own session "
            "(see backend/services/_tenant_config_urls.py's module docstring)"
        )


class _FakeResult:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one_or_none(self) -> object:
        return self._value


class _FakeDb:
    """A stand-in db whose `.execute()` returns queued values in order."""

    def __init__(self, values: list[object]) -> None:
        self._values = list(values)

    async def execute(self, _stmt: object) -> _FakeResult:
        return _FakeResult(self._values.pop(0))


@pytest.fixture(autouse=True)
def guard_session_seam():
    """Every test in this file runs with the seam wired to explode.

    Proves the functions under test never touch it — see the module
    docstring above. Uses ``override_session_factory`` (restores whatever
    factory was installed before this fixture ran) rather than
    ``reset_session_factory`` (which unconditionally restores the REAL
    ``AsyncSessionLocal`` and would clobber a session-scoped test override
    installed earlier in the run — see that function's own docstring).
    """
    with override_session_factory(_ExplodingFactory()):  # type: ignore[arg-type]
        yield


@pytest.mark.asyncio
async def test_get_public_url_returns_the_value_from_the_passed_db():
    db = _FakeDb(["https://backend.example.com"])
    assert await get_public_url(db) == "https://backend.example.com"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_get_public_url_raises_runtime_error_when_null():
    db = _FakeDb([None])
    with pytest.raises(RuntimeError, match="public_url is NULL"):
        await get_public_url(db)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_get_public_url_raises_runtime_error_when_empty_string():
    db = _FakeDb([""])
    with pytest.raises(RuntimeError, match="public_url is NULL"):
        await get_public_url(db)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_get_frontend_url_strips_whitespace_and_trailing_slash():
    db = _FakeDb(["  https://chat.example.com/  "])
    assert await get_frontend_url(db) == "https://chat.example.com"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_get_frontend_url_falls_back_to_public_url_when_null():
    # First execute() call reads frontend_url (None); the fallback then reads
    # public_url via a SECOND execute() call on the same fake db.
    db = _FakeDb([None, "https://backend.example.com"])
    assert await get_frontend_url(db) == "https://backend.example.com"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_get_frontend_url_falls_back_when_blank():
    db = _FakeDb(["   ", "https://backend.example.com"])
    assert await get_frontend_url(db) == "https://backend.example.com"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_get_frontend_url_propagates_public_url_runtime_error_when_both_unset():
    db = _FakeDb([None, None])
    with pytest.raises(RuntimeError, match="public_url is NULL"):
        await get_frontend_url(db)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Structural leg — see module docstring. A direct `AsyncSessionLocal` import
# bypasses the seam entirely, so the behavioural tests above cannot see it.
# ---------------------------------------------------------------------------


def test_module_never_imports_or_calls_a_session_opening_primitive():
    """Runs the shared AST detector (see
    ``backend/tests/fixtures/no_own_session.py``) directly against
    ``_tenant_config_urls.py``, closing the gap the behavioural tests above
    cannot: a hand-rolled ``from backend.db.session import AsyncSessionLocal``
    (or ``get_db``, or the seam's own ``get_default_session_factory``) added
    to that module would never trip the exploding-factory fixture, since it
    never goes through ``backend.services._session`` at all."""
    found = session_opening_violations(_MODULE_PATH)
    assert not found, (
        f"backend/services/_tenant_config_urls.py has {found} — this module "
        "must take the CALLER's db session and NEVER open its own (see the "
        "module's own docstring and this test's module docstring)."
    )
