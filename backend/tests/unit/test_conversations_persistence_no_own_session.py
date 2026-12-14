"""Structural guard: the conversations/admin-chat helper modules
must never open a session of their own.

``backend/services/_conversations_persistence.py``,
``backend/services/_conversations_crypto.py``,
``backend/services/_conversations_title_generator.py``,
``backend/services/_conversations_personas.py``, and
``backend/services/_admin_chat_persistence.py`` are
query/write-helper modules that deliberately DIVERGE from the normal
service shape:
instead of opening their own session (``async with
backend.services._session.session() as db: ...``), every function in them
takes the CALLER's already-open ``db`` and never owns a session — see each
module's docstring for why (``backend/api/chat.py`` holds one session across
a whole chat turn, including the failed-turn rollback-then-persist path;
``backend/automations/runner.py`` needs the run's own session; and
``backend/services/admin_chat.py`` / ``backend/services/conversations.py``
each call these helpers with a session they already opened per-call).

That invariant was, until this test, enforced by prose only — exactly the
same shape of risk ``test_automations_engine_no_own_session.py`` and
``test_auth_shared_no_own_session.py`` guard for their own domains. Someone
"cleaning up" one of these modules by switching a function to the normal
service shape, or reaching for ``AsyncSessionLocal()`` /
``async_sessionmaker(...)`` / ``AsyncSession(engine)`` directly, would still
pass every existing test — the function still returns the right VALUE, just
computed on the wrong CONNECTION (invisible to the failed-turn
rollback-then-persist path this domain specifically depends on — see
``_conversations_persistence.py``'s own module docstring for the full
mechanism). This test makes that a loud, immediate failure instead.

Explicit module list rather than a glob (unlike the automations-engine
guard's ``_automations_*.py`` glob): these five modules serve two distinct
domains — conversations and admin-chat — that do not share a common
filename prefix, so a single glob pattern can't name them without either
missing one or accidentally matching an unrelated file.

Uses the shared AST detector in ``backend/tests/fixtures/no_own_session.py``
(self-tests for the detector itself live once, in
``test_no_own_session_detector.py`` — see that module's docstring for the
detection rationale and each sibling ``test_*_no_own_session.py`` guard for
the same pattern applied to a different domain).
"""

from __future__ import annotations

from pathlib import Path

import pytest

import backend
from backend.tests.fixtures.no_own_session import session_opening_violations

REPO = Path(backend.__file__).resolve().parent.parent
_SERVICES_DIR = REPO / "backend" / "services"

GUARDED_MODULE_NAMES = (
    "_conversations_persistence.py",
    "_conversations_crypto.py",
    "_conversations_title_generator.py",
    "_conversations_personas.py",
    "_admin_chat_persistence.py",
)


def _guarded_modules() -> list[Path]:
    return [_SERVICES_DIR / name for name in GUARDED_MODULE_NAMES]


_MODULES = _guarded_modules()


def test_all_guarded_modules_exist():
    """Sanity check the explicit list itself — a typo'd filename would make
    that module's parametrized case vacuously absent instead of failing."""
    missing = [p for p in _MODULES if not p.is_file()]
    assert not missing, (
        f"expected these helper modules to exist: {missing} — "
        f"did one get renamed/moved without updating this guard's list?"
    )


@pytest.mark.parametrize("path", _MODULES, ids=lambda p: p.name)
def test_conversations_persistence_module_never_opens_its_own_session(path: Path):
    found = session_opening_violations(path)
    assert not found, (
        f"{path.relative_to(REPO)} has {found} — this helper must "
        f"take the CALLER's db session and NEVER open its own (see this "
        f"test's module docstring — this is exactly the edit that would "
        f"silently break the failed-turn rollback-then-persist path in "
        f"backend/api/chat.py)."
    )
