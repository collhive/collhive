"""``unattributed_model_calls`` is used only where it is allowlisted.

The decision: never skip a model that was called. The runtime
backstop (``backend/tests/conftest.py``) fails a test whose model call
Detailed view could not name. ``backend.agents.llm.unattributed_model_calls``
switches that check off, so this file keeps its use to the one documented
site: it scans ``backend/`` outside ``backend/tests/`` and fails on any other
use. Keyed by file plus a justification, never a line number. Shaped like
``test_no_bare_env_reads.py``.
"""

from __future__ import annotations

import ast
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_BACKEND = _REPO / "backend"
_NAME = "unattributed_model_calls"
_DEFINED_IN = "backend/agents/llm.py"

# file -> why a model call there legitimately has no trace to be named in.
ALLOWLIST: dict[str, str] = {
    "backend/services/personal_skills.py": (
        "the personal-skill SAVE-time guard screen: a save has no "
        "chat turn, so no audit event and no trace; the save logs its outcome instead"
    ),
}


def _uses() -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for path in sorted(_BACKEND.rglob("*.py")):
        rel = path.relative_to(_REPO).as_posix()
        if "tests" in path.relative_to(_BACKEND).parts or rel == _DEFINED_IN:
            continue
        tree = ast.parse(path.read_text(), filename=rel)
        for node in ast.walk(tree):
            func = node.func if isinstance(node, ast.Call) else None
            name = (
                func.id
                if isinstance(func, ast.Name)
                else func.attr
                if isinstance(func, ast.Attribute)
                else None
            )
            if name == _NAME:
                found.setdefault(rel, []).append(node.lineno)
    return found


def test_unattributed_model_calls_is_used_only_where_allowlisted():
    stray = {f: lines for f, lines in _uses().items() if f not in ALLOWLIST}
    assert not stray, (
        "unattributed_model_calls(...) silences the check that every model call is "
        "named in Detailed view (never skip a model that was called). "
        "Used outside the allowlist in:\n  "
        + "\n  ".join(f"{f} (line(s) {', '.join(map(str, ls))})" for f, ls in stray.items())
        + "\nRoute the call through backend.agents.llm's wrappers with the turn's "
        "audit_event_id and seq instead — see ARCHITECTURE.md §Model attribution. A new "
        "genuinely trace-less site needs a documented decision and an ALLOWLIST entry here."
    )


def test_every_allowlisted_site_still_uses_it():
    """A stale entry would leave a hole for a later use in that file."""
    used = _uses()
    assert set(ALLOWLIST) <= set(used), set(ALLOWLIST) - set(used)
