"""Every model call is attributed — the purpose-enumeration guard.

Detailed view names the model behind every step because every model call
goes through ``backend.agents.llm``'s wrappers, which record it in the
step's ``llm_step_models`` row. This file fails when a future caller could
slip through silently:

1. a wrapper call (``run_agent_with_retry*`` / ``run_agent_streaming*``)
   anywhere in ``backend/`` must name its ``agent_purpose`` — one of
   ``MODEL_STEP_PURPOSES`` — and pass ``audit_event_id=`` (without it the
   step has no trace to write its row to);
2. the purposes found that way, plus ``consult`` (the step a nested consult
   run opens), are exactly ``MODEL_STEP_PURPOSES`` — no stale entry;
3. no module calls ``.run`` / ``.run_stream`` / ``.run_sync`` / ``.iter``
   on a LOCAL NAME bound to ``Agent(...)`` in the same module — the plain
   shape of a call that bypasses the wrappers;
4. the Detailed view label table (chat-core's ``modelLabels.ts``) names
   every purpose.

A static scan, like ``test_no_bare_env_reads.py`` — and only that: it cannot
see an agent reached through an attribute (``self._agent.run``), a helper,
a parameter or ``getattr``. The runtime backstop for those is the autouse
fixture in ``backend/tests/conftest.py``, which fails any test whose model
call runs outside an attributable model step.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import backend.constants as constants
from backend.constants import CONSULT_STEP_PURPOSE, MODEL_STEP_PURPOSES

_REPO = Path(__file__).resolve().parents[3]
_BACKEND = _REPO / "backend"
_ENGINE = _BACKEND / "agents" / "llm.py"
_LABELS = _REPO / "packages" / "chat-core" / "src" / "modelLabels.ts"

_WRAPPERS = frozenset(
    {
        "run_agent_with_retry",
        "run_agent_with_retry_fallback",
        "run_agent_streaming",
        "run_agent_streaming_fallback",
    }
)
_DIRECT_CALLS = frozenset({"run", "run_stream", "run_sync", "iter", "run_stream_events"})


def _runtime_modules() -> list[Path]:
    return sorted(
        p
        for p in _BACKEND.rglob("*.py")
        if "tests" not in p.relative_to(_BACKEND).parts
        and "migrations" not in p.relative_to(_BACKEND).parts
    )


def _callee(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _purpose_value(node: ast.expr) -> str | None:
    """A string literal, or a ``backend.constants`` name bound to one."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        value = getattr(constants, node.id, None)
        return value if isinstance(value, str) else None
    return None


def _wrapper_calls() -> list[tuple[str, int, ast.Call]]:
    found = []
    for path in _runtime_modules():
        if path == _ENGINE:
            continue  # the wrappers themselves forward their own arguments
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _callee(node) in _WRAPPERS:
                found.append((str(path.relative_to(_REPO)), node.lineno, node))
    return found


def test_the_scan_finds_the_known_callers():
    """Guard the guard: a scan that finds nothing proves nothing."""
    files = {f for f, _ln, _n in _wrapper_calls()}
    assert {
        "backend/agents/supervisor.py",
        "backend/agents/groups/base.py",
        "backend/agents/chat_policy.py",
        "backend/admin_agent/agent.py",
        "backend/services/_conversations_title_generator.py",
    } <= files


def test_every_wrapper_call_names_a_known_purpose_and_its_trace():
    """A known purpose, and both ``audit_event_id=`` and ``seq=`` (a step with
    an audit id but no counter cannot place its row)."""
    problems = []
    for where, line, call in _wrapper_calls():
        kwargs = {k.arg: k.value for k in call.keywords if k.arg}
        purpose = _purpose_value(kwargs["agent_purpose"]) if "agent_purpose" in kwargs else None
        if purpose not in MODEL_STEP_PURPOSES:
            problems.append(f"{where}:{line} agent_purpose={purpose!r}")
        for key in ("audit_event_id", "seq"):
            value = kwargs.get(key)
            if value is None or (isinstance(value, ast.Constant) and value.value is None):
                problems.append(f"{where}:{line} passes no {key}= — its row cannot be written")
    assert not problems, (
        "Every model call must be attributed in Detailed view: name the "
        "purpose (add a new one to MODEL_STEP_PURPOSES and modelLabels.ts) and pass "
        "the turn's audit_event_id= and seq=:\n  " + "\n  ".join(problems)
    )


def test_the_purposes_in_use_are_exactly_the_closed_set():
    used = {
        _purpose_value(k.value)
        for _w, _l, call in _wrapper_calls()
        for k in call.keywords
        if k.arg == "agent_purpose"
    }
    assert used | {CONSULT_STEP_PURPOSE} == set(MODEL_STEP_PURPOSES)


def test_no_module_calls_an_agent_directly():
    problems = []
    for path in _runtime_modules():
        if path == _ENGINE:
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        agents: set[str] = set()
        for node in ast.walk(tree):
            value = None
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign):
                value, targets = node.value, node.targets
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                value, targets = node.value, [node.target]
            if isinstance(value, ast.Call) and _callee(value) == "Agent":
                agents |= {t.id for t in targets if isinstance(t, ast.Name)}
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _DIRECT_CALLS
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in agents
            ):
                problems.append(f"{path.relative_to(_REPO)}:{node.lineno}")
    assert not problems, (
        "A direct call on a local Agent(...) bypasses the wrappers that attribute the "
        "model — call run_agent_with_retry_fallback instead (this scan sees "
        "only that shape; backend/tests/conftest.py checks every call at run time):\n  "
        + "\n  ".join(problems)
    )


def test_the_detailed_view_labels_name_every_purpose():
    source = _LABELS.read_text()
    block = re.search(r"STEP_PURPOSE_LABELS[^{]*\{(.*?)\n\};", source, re.S)
    assert block, "STEP_PURPOSE_LABELS not found in modelLabels.ts"
    keys = set(re.findall(r"^\s*([a-z_]+):", block.group(1), re.M))
    assert keys == set(MODEL_STEP_PURPOSES)
