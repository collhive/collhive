"""Structural guard: the agent-dispatch-path helper modules must never
open a session of their own.

``backend/services/_group_subagent.py``, ``backend/services/_supervisor.py``,
``backend/services/_chat_policy.py``, ``backend/services/_mutating.py``,
``backend/services/_tool_resolver.py``, and
``backend/services/_automation_ai_step.py`` are query/write-helper modules
that deliberately DIVERGE from the normal service shape: instead of
opening their own session (``async with backend.services._session.session()
as db: ...``), every function in them takes the CALLER's already-open
``db`` and never owns a session — see each module's docstring for why.

``_automation_ai_step.py`` backs
``backend/automations/ai_step_dispatch.py``'s two Source-dispatch helpers,
called mid-automation-run on the runner's own already-open session (the
same session the ``ceiling_context`` gate and the audit/delivery writes
around it observe) — a session-opening helper here would be the exact same
class of transaction-snapshot desync ``_group_subagent.py`` is guarded
against below, just for the automations dispatch path instead of the chat
one.

This is the second-most security-critical instance of the pattern in the
codebase, after the RBAC/identity/OAuth-consent guard
(``test_security_core_no_own_session.py``). ``_group_subagent.py`` backs the
per-call tool-dispatch chokepoint in ``backend/agents/groups/base.py``
(RBAC + the automation autonomy ceiling re-checked on EVERY tool call, on the
turn's own session — a helper here reaching for a second connection would
not break the check's correctness, but WOULD mean the chokepoint is no
longer reading the same transaction snapshot as the rest of the turn, which
is exactly the property the chokepoint depends on). ``_supervisor.py`` and
``_chat_policy.py`` back the pre-routing chat-policy guard, which must also
observe the turn's own session. ``_mutating.py`` and ``_tool_resolver.py``
are reached both from request-scoped admin services (which already own a
session) and from the dispatch loop itself — a session-opening helper here
would silently add a connection-per-call in the loop, the same class of bug
docs/claude-roles/CLAUDE-CODER.md's no-own-session section calls out for the dispatch path
specifically.

That invariant is, until this test, enforced by prose only — exactly the
same shape of risk the sibling guards
(``test_security_core_no_own_session.py``,
``test_automations_engine_no_own_session.py``,
``test_auth_shared_no_own_session.py``,
``test_conversations_persistence_no_own_session.py``) cover for their own
domains. This makes it a loud, immediate failure instead.

Explicit module list rather than a glob: these seven modules serve distinct
call sites (the subagent tool loop, the Supervisor's routing turn, the chat
policy guard, mutating-flag inference, tool-metadata resolution, the
ai_step Source dispatch, and the mid-turn attachment-modality check that
both the subagent and the Supervisor make) that do not
share a common filename prefix.

Uses the shared AST detector in ``backend/tests/fixtures/no_own_session.py``
(self-tests for the detector itself live once, in
``test_no_own_session_detector.py`` — see that module's docstring for the
detection rationale).
"""

from __future__ import annotations

from pathlib import Path

import pytest

import backend
from backend.tests.fixtures.no_own_session import session_opening_violations

REPO = Path(backend.__file__).resolve().parent.parent
_SERVICES_DIR = REPO / "backend" / "services"

GUARDED_MODULE_NAMES = (
    "_group_subagent.py",
    "_supervisor.py",
    "_chat_policy.py",
    "_mutating.py",
    "_tool_resolver.py",
    "_automation_ai_step.py",
    "_model_modalities.py",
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
def test_dispatch_path_module_never_opens_its_own_session(path: Path):
    found = session_opening_violations(path)
    assert not found, (
        f"{path.relative_to(REPO)} has {found} — this helper must "
        f"take the CALLER's db session and NEVER open its own (see this "
        f"test's module docstring — for _group_subagent.py in particular, "
        f"this is exactly the edit that would desynchronize the "
        f"per-call RBAC/autonomy-ceiling chokepoint from the turn's own "
        f"transaction)."
    )
