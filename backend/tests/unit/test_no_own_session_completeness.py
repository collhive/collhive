"""Closes the drift the seven ``test_*_no_own_session.py`` guards could
otherwise accumulate silently.

Each guard hand-maintains its own list of which ``backend/services/_*.py``
modules must never open their own session (or, for the automations-engine
guard, a filename glob). Nothing tied that union back to the actual
directory contents — a new private module could land under
``backend/services/`` and simply never be added to any guard's list, with no
test anywhere pointing that out. This test closes that gap: it enumerates
every ``backend/services/_*.py`` module on disk (excluding ``__init__.py``)
and asserts each one is EITHER covered by a guard's ``GUARDED_MODULE_NAMES``
tuple OR listed in ``EXEMPT_MODULES`` below with a written reason. A new
private module then either gets a guard or forces whoever added it to state,
in this file, why it doesn't need one — the list can no longer silently fall
behind the directory.

``EXEMPT_MODULES`` is deliberately short and each entry is deliberately a
real, checked reason, not a rubber stamp — see the module's own docstring
before adding an entry here. At the time this test was written, exactly one
private module is unguarded and legitimately so:

  - ``_session.py`` is the seam itself (see its own docstring) — the one
    place a session IS opened. Every guard above exists to keep every OTHER
    module from reaching around it; the seam reaching for
    ``AsyncSessionLocal`` is not a violation, it's the point.

Two other classes of session-owning code were reviewed while writing this
test and are NOT exempted here because they are not private
``backend/services/_*.py`` modules in the first place, so this glob never
sees them:

  - The four fire-and-forget insert primitives (``insert_audit_event``,
    ``insert_trace_event``, ``insert_admin_action``,
    ``insert_audit_tool_call_step``) live in ``backend/services/audit.py`` —
    a PUBLIC service module (no leading underscore), not a private helper.
    They call ``AsyncSessionLocal()`` directly and are right to (see
    docs/claude-roles/CLAUDE-CODER.md's "One named exception: fire-and-forget writers").
  - The automations engine's session-level advisory lock
    (``_automations_lock.py``) legitimately needs the CALLER's session held
    across several commits — but that's exactly why it takes the caller's
    ``db`` and never opens its own, so it's one of the GUARDED modules
    above, not an exemption.
"""

from __future__ import annotations

from pathlib import Path

import backend
from backend.tests.unit.test_auth_shared_no_own_session import (
    GUARDED_MODULE_NAMES as _AUTH_SHARED,
)
from backend.tests.unit.test_automations_engine_no_own_session import (
    GUARDED_MODULE_NAMES as _AUTOMATIONS_ENGINE,
)
from backend.tests.unit.test_conversations_persistence_no_own_session import (
    GUARDED_MODULE_NAMES as _CONVERSATIONS_PERSISTENCE,
)
from backend.tests.unit.test_dev_seed_no_own_session import (
    GUARDED_MODULE_NAMES as _DEV_SEED,
)
from backend.tests.unit.test_dispatch_path_no_own_session import (
    GUARDED_MODULE_NAMES as _DISPATCH_PATH,
)
from backend.tests.unit.test_manifest_removals_no_own_session import (
    GUARDED_MODULE_NAMES as _MANIFEST_REMOVALS,
)
from backend.tests.unit.test_mcp_oauth_setup_no_own_session import (
    GUARDED_MODULE_NAMES as _MCP_OAUTH_SETUP,
)
from backend.tests.unit.test_own_automation_steps_no_own_session import (
    GUARDED_MODULE_NAMES as _OWN_AUTOMATION_STEPS,
)
from backend.tests.unit.test_persona_server_refs_no_own_session import (
    GUARDED_MODULE_NAMES as _PERSONA_SERVER_REFS,
)
from backend.tests.unit.test_personal_skills_cascade_no_own_session import (
    GUARDED_MODULE_NAMES as _PERSONAL_SKILLS_CASCADE,
)
from backend.tests.unit.test_runtime_tail_services import (
    GUARDED_MODULE_NAMES as _RUNTIME_TAIL_SERVICES,
)
from backend.tests.unit.test_security_core_no_own_session import (
    GUARDED_MODULE_NAMES as _SECURITY_CORE,
)
from backend.tests.unit.test_tenant_config_urls_no_own_session import (
    GUARDED_MODULE_NAMES as _TENANT_CONFIG_URLS,
)
from backend.tests.unit.test_user_tool_views_no_own_session import (
    GUARDED_MODULE_NAMES as _USER_TOOL_VIEWS,
)
from backend.tests.unit.test_wrapper_key_rules_no_own_session import (
    GUARDED_MODULE_NAMES as _WRAPPER_KEY_RULES,
)

REPO = Path(backend.__file__).resolve().parent.parent
_SERVICES_DIR = REPO / "backend" / "services"

GUARDED_MODULE_NAMES: frozenset[str] = frozenset(
    _AUTH_SHARED
    + _AUTOMATIONS_ENGINE
    + _CONVERSATIONS_PERSISTENCE
    + _DEV_SEED
    + _DISPATCH_PATH
    + _MANIFEST_REMOVALS
    + _MCP_OAUTH_SETUP
    + _OWN_AUTOMATION_STEPS
    + _RUNTIME_TAIL_SERVICES
    + _PERSONA_SERVER_REFS
    + _PERSONAL_SKILLS_CASCADE
    + _SECURITY_CORE
    + _TENANT_CONFIG_URLS
    # A public module, outside the ``_*.py`` glob below, listed
    # so the union names every module a guard covers.
    + _USER_TOOL_VIEWS
    + _WRAPPER_KEY_RULES
)

# module basename -> the real, checked reason it legitimately owns its own
# session (see the module docstring above for what does and doesn't belong
# here). Every entry must be backed by actually reading the module.
EXEMPT_MODULES: dict[str, str] = {
    "_session.py": (
        "the seam itself — this is the one module that is SUPPOSED to open "
        "a session (via backend.db.session.AsyncSessionLocal); every guard "
        "above exists to keep every other module from reaching around it."
    ),
}


def _all_private_service_modules() -> list[Path]:
    return sorted(p for p in _SERVICES_DIR.glob("_*.py") if p.name != "__init__.py")


def test_exempt_modules_still_exist():
    """A stale exemption (module renamed/deleted) should be noticed and
    cleaned up, not silently kept around forever."""
    missing = [name for name in EXEMPT_MODULES if not (_SERVICES_DIR / name).is_file()]
    assert not missing, (
        f"EXEMPT_MODULES names {missing} but no such file exists under "
        f"{_SERVICES_DIR} — remove the stale entry."
    )


def test_guarded_and_exempt_do_not_overlap():
    """A module can't simultaneously be 'must never open a session' and
    'legitimately opens its own session' — that would be a contradiction
    between two of this file's own tests, not a real state of the world."""
    overlap = GUARDED_MODULE_NAMES & EXEMPT_MODULES.keys()
    assert not overlap, (
        f"{sorted(overlap)} appear(s) in both a guard's GUARDED_MODULE_NAMES "
        f"and EXEMPT_MODULES — pick one; a module cannot be both guarded and "
        f"exempt."
    )


def test_every_private_service_module_is_guarded_or_exempted():
    """The completeness check: every backend/services/_*.py module on disk
    must be accounted for, one way or the other.

    Failing here means a NEW private module was added and forgotten — either
    add it to a guard's GUARDED_MODULE_NAMES (if it should take the caller's
    db like its siblings) or add it to EXEMPT_MODULES above with a real,
    checked reason (if it legitimately owns its own session)."""
    on_disk = {p.name for p in _all_private_service_modules()}
    accounted_for = GUARDED_MODULE_NAMES | EXEMPT_MODULES.keys()
    unaccounted = sorted(on_disk - accounted_for)
    assert not unaccounted, (
        f"backend/services/{unaccounted} exist but are neither guarded by a "
        f"test_*_no_own_session.py GUARDED_MODULE_NAMES list nor listed in "
        f"EXEMPT_MODULES in this file — see this file's module docstring."
    )
