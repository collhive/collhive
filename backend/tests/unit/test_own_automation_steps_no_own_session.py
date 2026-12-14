"""Guard for ``backend/services/_own_automation_steps.py``.

The module holds the persona / personal-skill rules the automation create,
builder, graph-save and personal-skill-delete paths run on the CALLER's
session — it must never open one of its own (the private-helper rule).
Single-module guard file, like ``test_tenant_config_urls_no_own_session.py``:
the structural leg runs the shared AST detector against the module (a direct
``AsyncSessionLocal`` import included), and the behavioural leg proves the
seam is never touched by a call that has nothing to do.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

import backend
from backend.services._own_automation_steps import (
    automation_counts_by_skill,
    own_step_issues,
    pause_automations_using_skill,
)
from backend.services._session import override_session_factory
from backend.tests.fixtures.no_own_session import session_opening_violations

_MODULE_PATH = Path(backend.__file__).resolve().parent / "services" / "_own_automation_steps.py"

GUARDED_MODULE_NAMES = (_MODULE_PATH.name,)


class _ExplodingFactory:
    def __call__(self):
        raise AssertionError("_own_automation_steps must never open its own session")


class _EmptyResult:
    def all(self):
        return []

    def scalars(self):
        return self

    def first(self):
        return None


class _FakeDb:
    async def execute(self, _stmt):
        return _EmptyResult()


@pytest.fixture(autouse=True)
def guard_session_seam():
    with override_session_factory(_ExplodingFactory()):  # type: ignore[arg-type]
        yield


def test_module_never_opens_its_own_session():
    assert session_opening_violations(_MODULE_PATH) == []


@pytest.mark.asyncio
async def test_functions_run_on_the_callers_db_only():
    db = _FakeDb()
    assert await automation_counts_by_skill(db, uuid4(), []) == {}  # type: ignore[arg-type]
    assert await pause_automations_using_skill(db, uuid4(), uuid4()) == 0  # type: ignore[arg-type]
    assert (
        await own_step_issues(
            db,  # type: ignore[arg-type]
            user_id=None,
            persona_id=None,
            payload_steps=[],
            existing_steps={},
            blocks_by_id={},
        )
        == []
    )
