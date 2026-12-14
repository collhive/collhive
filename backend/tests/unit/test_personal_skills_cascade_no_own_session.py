"""Unit tests for backend/services/_personal_skills_cascade.py (re-keyed onto
home personas).

``cascade_or_raise_on_personal_skills_for_server`` is called from the
server delete guards (``mcp_servers.py``, ``local_mcp_servers.py``,
``api_wrappers.py``) — a server delete, where a personal skill's tools are
declared per-tool and may span more than one server, so only the affected
skill_tools rows may need to go. (Its persona/group-delete sibling went
with skill groups, a persona delete is never refused.) Each
caller already holds an open session for its own delete — the helper takes
that CALLER's ``db`` and must never open a second one of its own,
mirroring every other private-service-helper guard in this directory.
Whether a skill is personal is itself read on that ``db`` (a private
persona offers it — ``_persona_scope.personal_skill_owners``).

Dedicated single-module guard file, not an addition to a sibling guard's
``GUARDED_MODULE_NAMES`` list — see ``test_tenant_config_urls_no_own_
session.py``'s own docstring for why: a shared list is exactly the kind of
line concurrent slices collide on editing, while a dedicated file importing
the shared AST detector has no such collision surface.

Two independent legs, same rationale as the sibling guards: BEHAVIOURAL
(the seam explodes if called; the function still works against a bare fake
``db``) catches a call THROUGH the seam, but not a direct
``from backend.db.session import AsyncSessionLocal`` — that's what the
STRUCTURAL leg (the shared AST detector) catches instead.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Select

import backend
from backend.services._personal_skills_cascade import (
    cascade_or_raise_on_personal_skills_for_server,
)
from backend.services._session import override_session_factory
from backend.services.errors import ConflictError
from backend.tests.fixtures.no_own_session import session_opening_violations

_SERVICES = Path(backend.__file__).resolve().parent / "services"
_MODULE_PATH = _SERVICES / "_personal_skills_cascade.py"
# `_persona_scope.py` holds the shared "usable persona" /
# "personal skill" SQL both the cascade above and the access chokepoint run
# on the CALLER's session — guarded here, structurally, alongside it.
_PERSONA_SCOPE_PATH = _SERVICES / "_persona_scope.py"

GUARDED_MODULE_NAMES = (_MODULE_PATH.name, _PERSONA_SCOPE_PATH.name)


class _Skill:
    def __init__(self, *, owner_user_id, name="skill"):
        self.id = uuid4()
        # Not a column any more — the fake db below answers the
        # ownership SELECT from it.
        self.owner_user_id = owner_user_id
        self.name = name


class _ExplodingFactory:
    """Stands in for the real session factory — calling it is a test failure."""

    def __call__(self):
        raise AssertionError(
            "cascade_or_raise_on_personal_skills_for_server must never open its own session "
            "(see backend/services/_personal_skills_cascade.py's module docstring)"
        )


class _FakeResult:
    """A stand-in for the ``Result`` a SELECT's ``db.execute()`` returns —
    only ``.all()`` is exercised by the code under test."""

    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def all(self) -> list[tuple]:
        return self._rows


class _FakeSelectAwareDb:
    """Records every ``.execute()``; the one SELECT — the ownership read —
    gets back ``(skill_id, owner_user_id)`` of every personal skill among
    *skills*. A DELETE returns ``None``."""

    def __init__(self, skills: list[_Skill]) -> None:
        self.executed: list[object] = []
        self._selects = [
            [(s.id, s.owner_user_id) for s in skills if s.owner_user_id is not None],
        ]

    async def execute(self, stmt: object):
        self.executed.append(stmt)
        if isinstance(stmt, Select):
            return _FakeResult(self._selects.pop(0))
        return None

    @property
    def writes(self) -> list[object]:
        return [s for s in self.executed if not isinstance(s, Select)]


@pytest.fixture(autouse=True)
def guard_session_seam():
    """Every test in this file runs with the seam wired to explode — see
    the module docstring above. Uses ``override_session_factory`` (not
    ``reset_session_factory``), matching every sibling guard's own reasoning
    for not clobbering a session-scoped test override installed earlier."""
    with override_session_factory(_ExplodingFactory()):  # type: ignore[arg-type]
        yield


# ---------------------------------------------------------------------------
# cascade_or_raise_on_personal_skills_for_server — the server-scoped sibling
# See the module docstring above.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_server_scoped_raises_on_non_personal_blocker_without_writing():
    non_personal = _Skill(owner_user_id=None, name="shared")
    db = _FakeSelectAwareDb([non_personal])

    with pytest.raises(ConflictError):
        await cascade_or_raise_on_personal_skills_for_server(
            db,  # type: ignore[arg-type]
            uuid4(),
            [non_personal],
            message_fn=lambda skills: f"{len(skills)} skill(s)",
        )
    assert db.writes == []


@pytest.mark.asyncio
async def test_server_scoped_no_blockers_at_all_is_a_no_op():
    db = _FakeSelectAwareDb([])
    await cascade_or_raise_on_personal_skills_for_server(
        db,  # type: ignore[arg-type]
        uuid4(),
        [],
        message_fn=lambda skills: "unreachable",
    )
    assert db.writes == []


@pytest.mark.asyncio
async def test_server_scoped_personal_skill_loses_only_this_servers_tools():
    """A personal blocker is never deleted: only its skill_tools rows on
    THIS server go, whether it keeps tools on another server or is left
    tool-less (valid — before it, a skill
    whose only tools were here was deleted whole)."""
    personal = _Skill(owner_user_id=uuid4(), name="personal")
    db = _FakeSelectAwareDb([personal])

    await cascade_or_raise_on_personal_skills_for_server(
        db,  # type: ignore[arg-type]
        uuid4(),
        [personal],
        message_fn=lambda skills: "unreachable — no non-personal blocker",
    )
    # One SELECT (ownership) + one DELETE, on skill_tools — never on skills.
    assert len(db.executed) == 2
    assert [w.table.name for w in db.writes] == ["skill_tools"]


# ---------------------------------------------------------------------------
# Structural leg — see module docstring. A direct `AsyncSessionLocal` import
# bypasses the seam entirely, so the behavioural tests above cannot see it.
# ---------------------------------------------------------------------------


def test_module_never_imports_or_calls_a_session_opening_primitive():
    """Runs the shared AST detector (see
    ``backend/tests/fixtures/no_own_session.py``) directly against
    ``_personal_skills_cascade.py``, closing the gap the behavioural tests
    above cannot: a hand-rolled ``from backend.db.session import
    AsyncSessionLocal`` (or ``get_db``, or the seam's own
    ``get_default_session_factory``) added to that module would never trip
    the exploding-factory fixture, since it never goes through
    ``backend.services._session`` at all."""
    found = session_opening_violations(_MODULE_PATH)
    assert not found, (
        f"backend/services/_personal_skills_cascade.py has {found} — this "
        "module must take the CALLER's db session and NEVER open its own "
        "(see the module's own docstring and this test's module docstring)."
    )


def test_persona_scope_never_imports_or_calls_a_session_opening_primitive():
    """Same structural leg for ``_persona_scope.py``: its
    helpers run on the access chokepoint's own session, per call."""
    found = session_opening_violations(_PERSONA_SCOPE_PATH)
    assert not found, f"backend/services/_persona_scope.py has {found}"
