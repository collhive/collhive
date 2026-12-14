"""Self-tests for the shared ``session_opening_violations`` AST detector
(``backend/tests/fixtures/no_own_session.py``).

The detector backs every ``test_*_no_own_session.py`` structural guard.
Until consolidated it was copied into each of those six files
separately, and one copy (``test_runtime_tail_services.py``) carried NO
self-tests at all — a detector that silently stops detecting is worse than
no detector, because the green guard test advertises a guarantee that is
gone. Consolidating the detector into one shared module means this battery
now lives exactly once and covers every guard that imports it.

Red-by-injection: each fixture below proves the detector actually catches
one violation FORM, not just that today's real guarded modules happen to be
clean (the original
guard had this exact gap — bare caught, aliased missed, get_db missed). See
``backend/tests/fixtures/no_own_session.py``'s module docstring for why
detection needs two independent legs.
"""

from __future__ import annotations

from pathlib import Path

from backend.tests.fixtures.no_own_session import session_opening_violations

_BARE_CALL_SOURCE = """
from backend.services._session import session

async def foo(db):
    async with session() as s:
        return s
"""

_ALIASED_IMPORT_SOURCE = """
from backend.services._session import session as _seam_session

async def foo():
    async with _seam_session() as s:
        return s
"""

_GET_DB_SOURCE = """
from backend.db.session import get_db

async def foo():
    db = get_db()
    return db
"""

# Module-attribute call form: imports the MODULE (an `ast.Import`, not an
# `ast.ImportFrom`), so the import-matching leg — which only inspects
# `ImportFrom` nodes — cannot fire here. Only the call-name leg's "get_db" in
# FORBIDDEN_CALL_NAMES catches this. Pins that entry: _GET_DB_SOURCE above
# would still be caught by the import leg alone even if "get_db" were removed
# from FORBIDDEN_CALL_NAMES, so it does not actually prove the call-name leg
# is load-bearing for get_db.
_GET_DB_ATTRIBUTE_CALL_SOURCE = """
import backend.db.session as db_session

async def foo():
    db = db_session.get_db()
    return db
"""

# get_default_session_factory then calling the returned factory. The CALL is
# `_FACTORY()` — a bare Name call whose name is "_FACTORY", matching nothing
# in FORBIDDEN_CALL_NAMES — so only the import-matching leg catches this.
_SESSION_FACTORY_SOURCE = """
from backend.services._session import get_default_session_factory

_FACTORY = get_default_session_factory()

async def foo():
    async with _FACTORY() as s:
        return s
"""

# AsyncSession(engine) hand-roll. The CALL is `AsyncSession(engine)` — name
# "AsyncSession", matching nothing in FORBIDDEN_CALL_NAMES — so only the
# import-matching leg (on `engine`) catches this.
_ENGINE_HANDROLL_SOURCE = """
from backend.db.session import engine
from sqlalchemy.ext.asyncio import AsyncSession

async def foo():
    async with AsyncSession(engine) as s:
        return s
"""

_CLEAN_SOURCE = """
async def foo(db):
    return await db.get(object, 1)
"""


def _write(tmp_path: Path, name: str, source: str) -> Path:
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return path


def test_detector_catches_bare_session_call(tmp_path):
    path = _write(tmp_path, "bare.py", _BARE_CALL_SOURCE)
    found = session_opening_violations(path)
    assert found, "a bare `session()` call must be flagged"


def test_detector_catches_aliased_session_import(tmp_path):
    """`import session as _seam_session` then
    calling the ALIAS. Call-name matching alone misses this — only the
    import-matching leg catches it."""
    path = _write(tmp_path, "aliased.py", _ALIASED_IMPORT_SOURCE)
    found = session_opening_violations(path)
    assert found, (
        "an aliased `from backend.services._session import session as "
        "_seam_session` must be flagged even though no call in the file is "
        "spelled `session(...)`"
    )


def test_detector_catches_get_db_call(tmp_path):
    path = _write(tmp_path, "get_db.py", _GET_DB_SOURCE)
    found = session_opening_violations(path)
    assert found, "a `get_db()` call/import must be flagged"


def test_detector_catches_get_db_module_attribute_call(tmp_path):
    """Pins that "get_db" in FORBIDDEN_CALL_NAMES is load-bearing on its own:
    this fixture imports the MODULE (no `ImportFrom` of the name `get_db` for
    the import leg to match) and calls `db_session.get_db()` — only the
    call-name leg can catch it."""
    path = _write(tmp_path, "get_db_attr.py", _GET_DB_ATTRIBUTE_CALL_SOURCE)
    found = session_opening_violations(path)
    assert found, (
        "a module-attribute `db_session.get_db()` call must be flagged even "
        "without a matching `from ... import get_db`"
    )


def test_detector_catches_get_default_session_factory_then_call(tmp_path):
    """HIGHEST PLAUSIBILITY evasion:
    `get_default_session_factory()` deliberately returns the REAL
    `AsyncSessionLocal`, ignoring any test override — a helper reaching for
    it would open a fresh connection AND escape the test transaction. The
    call itself (`_FACTORY()`) is unnameable in advance, so only the
    import-matching leg catches this."""
    path = _write(tmp_path, "session_factory.py", _SESSION_FACTORY_SOURCE)
    found = session_opening_violations(path)
    assert found, (
        "importing `get_default_session_factory` from `backend.services._session` "
        "must be flagged, regardless of what the returned factory is later called"
    )


def test_detector_catches_asyncsession_engine_handroll(tmp_path):
    """`AsyncSession(engine)` hand-rolls a fresh session bypassing the seam
    entirely. The call name is
    "AsyncSession", not in FORBIDDEN_CALL_NAMES, so only the import-matching
    leg (on `engine`) catches this."""
    path = _write(tmp_path, "engine_handroll.py", _ENGINE_HANDROLL_SOURCE)
    found = session_opening_violations(path)
    assert found, (
        "importing `engine` from `backend.db.session` must be flagged, "
        "regardless of what it is later passed to"
    )


def test_detector_is_clean_on_ordinary_db_taking_code(tmp_path):
    """Sanity check the detector isn't trivially over-broad."""
    path = _write(tmp_path, "clean.py", _CLEAN_SOURCE)
    assert session_opening_violations(path) == []
