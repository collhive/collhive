"""Automation variable-namespace resolver + reference validation.

Pure logic, ADDITIVE to the graph schema — no execution, no API, no
migration. This module builds the primitives the runner and the Validate
button will call:

  parse_references()               — extract ``{root.path}`` tokens from text.
  available_roots()                — which roots (trigger/each/output_keys)
                                      are legally usable at a given step,
                                      per the DAG + for_each containment.
  validate_automation_references() — classify every reference in an
                                      automation's steps as fine / a mistake.
  resolve()                        — runtime substitution of tokens against a
                                      concrete namespace (the runner builds this as
                                      it executes).
  resolve_raw()                    — like resolve(), but preserves the
                                      resolved value's native Python type when
                                      the text is exactly one whole token
                                      (a for_each step's
                                      ``list_ref`` needs an actual ``list``,
                                      not a stringified rendering of one).
  graph_view()                     — the ONLY ORM-aware piece: converts the
                                      ``Automation`` ORM graph into the
                                      plain dict/list shapes the functions
                                      above consume, so they stay unit-testable
                                      without a DB.

Token grammar
-------------
A reference is ``{<root>}`` or ``{<root>.<dotted.path>}`` where ``<root>``
and every path segment match ``[A-Za-z0-9_]+``. Text that doesn't match this
shape (unbalanced braces, spaces, empty segments, …) is simply not a
reference — ``parse_references`` never raises on malformed input, it just
finds nothing there.

Roots
-----
``trigger`` — reserved; the firing trigger's output/payload. Always
              available to every step in the automation.
``each``    — reserved; the current ``for_each`` loop item. Available only
              to steps nested (directly or via nested loops) inside a
              ``for_each`` step (walked via ``container_step_id``).
any step's ``output_key`` — that step's output, keyed by its stable slug.
              Available to a referencing step only if the producing step is
              a transitive predecessor (ancestor) of the referencing step in
              the DAG (``automation_edges``, followed backward) — i.e. it is
              guaranteed to have already run. A step whose ``output_key`` is
              real but which is NOT an ancestor (runs after, or lives on an
              unconnected/sibling branch) is a *forward reference* — a
              distinct validation error from an unknown root entirely.

``trigger``/``each`` are reserved: a step that sets its own ``output_key``
to either of those strings collides with a built-in root and is itself
invalid (``reserved_output_key`` — see ``validate_automation_references``),
independent of anything anyone references.

Steps/edges as plain data
--------------------------
The analysis functions deliberately take **plain dicts/lists**, not ORM
objects, so they're fast, DB-free unit tests (see
``backend/tests/unit/test_automation_variables.py``):

  step dict: {"id": str, "output_key": str | None, "role": str,
              "container_step_id": str | None, "params": dict}
              (``params`` only needed by ``validate_automation_references``;
              ``available_roots`` only reads id/output_key/role/container_step_id.)
  edge dict: {"from_step_id": str, "to_step_id": str}

``graph_view()`` is the sole adapter that builds these from the ORM
(``AutomationStep``/``AutomationEdge``) — everything else in this module is
ORM-free by construction.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from backend.db.constants import StepRole

if TYPE_CHECKING:
    from backend.db.models.automations import Automation

# --- Token grammar ----------------------------------------------------------

# {root} or {root.path.segments} — root/segments are [A-Za-z0-9_]+.
_TOKEN_RE = re.compile(r"\{([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*)\}")

# Root names that are built into every automation's namespace and can never
# be used as a step's output_key (see the module docstring).
RESERVED_ROOTS: frozenset[str] = frozenset({"trigger", "each"})


@dataclass(frozen=True)
class Reference:
    """One parsed ``{root.path}`` token."""

    root: str
    path: tuple[str, ...]
    raw: str  # the full matched token, e.g. "{trigger.payload.amount}"


def parse_references(text: str | None) -> list[Reference]:
    """Extract every well-formed ``{root.path}`` token from ``text``.

    Malformed/non-matching braces (stray "{", "{}", "{a b}", "{a.}", …) are
    silently skipped — this never raises. Safe to call on any string,
    including ``None`` (returns ``[]``).
    """
    if not text:
        return []
    refs: list[Reference] = []
    for m in _TOKEN_RE.finditer(text):
        full = m.group(1)
        parts = full.split(".")
        root, path = parts[0], tuple(parts[1:])
        refs.append(Reference(root=root, path=path, raw=m.group(0)))
    return refs


def _iter_strings(value: Any) -> list[str]:
    """Recursively collect every string leaf out of a JSON-shaped value.

    ``params`` (and any block config nested inside it) is arbitrary
    JSON — dicts/lists/scalars. Reference tokens can appear in ANY string
    value (not just a hardcoded "instruction" key), so this walks the whole
    structure rather than special-casing field names.
    """
    out: list[str] = []

    def _walk(v: Any) -> None:
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for item in v.values():
                _walk(item)
        elif isinstance(v, (list, tuple)):
            for item in v:
                _walk(item)
        # numbers/bools/None: nothing to walk.

    _walk(value)
    return out


# --- Availability analysis ---------------------------------------------------


def available_roots(
    steps: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    target_step_id: str,
) -> set[str]:
    """Which roots are legally referenceable from ``target_step_id``.

    - ``"trigger"`` is always included.
    - ``"each"`` is included iff ``target_step_id`` is nested (directly, or
      through nested loops) inside a ``for_each`` step — walked via the
      ``container_step_id`` chain.
    - a step's ``output_key`` is included iff that step is a transitive
      predecessor of ``target_step_id`` in the DAG described by ``edges``
      (followed backward). The graph is acyclic (the invariant), so this
      terminates and ancestry is well-defined.

    ``steps``/``edges`` are the plain dict shapes described in the module
    docstring. Unknown ``target_step_id`` (not present in ``steps``) simply
    yields ``{"trigger"}`` — no ancestors, no container.
    """
    steps_by_id = {s["id"]: s for s in steps}
    roots: set[str] = {"trigger"}

    # --- each: walk the container_step_id chain looking for an enclosing
    # for_each. Guards against a (should-never-happen) cycle with a visited set.
    target = steps_by_id.get(target_step_id)
    visited_containers: set[str] = set()
    current = target.get("container_step_id") if target else None
    while current is not None and current not in visited_containers:
        visited_containers.add(current)
        container = steps_by_id.get(current)
        if container is None:
            break
        if container.get("role") == StepRole.FOR_EACH:
            roots.add("each")
        current = container.get("container_step_id")

    # --- ancestors: BFS backward over edges from target_step_id.
    predecessors: dict[str, set[str]] = {}
    for e in edges:
        predecessors.setdefault(e["to_step_id"], set()).add(e["from_step_id"])

    ancestors: set[str] = set()
    stack = [target_step_id]
    seen = {target_step_id}
    while stack:
        node = stack.pop()
        for pred in predecessors.get(node, ()):
            if pred not in seen:
                seen.add(pred)
                ancestors.add(pred)
                stack.append(pred)

    for anc_id in ancestors:
        anc = steps_by_id.get(anc_id)
        if anc is not None and anc.get("output_key"):
            roots.add(anc["output_key"])

    return roots


# --- Validation --------------------------------------------------------------

ReferenceIssueType = Literal[
    "unknown_reference",
    "forward_reference",
    "each_outside_loop",
    "reserved_output_key",
]


@dataclass(frozen=True)
class ReferenceIssue:
    """One validation finding, attached to the step that caused it.

    ``raw`` is the offending token text (e.g. ``"{payment.result}"``) for the
    three reference-classification issue types, or the bare offending
    ``output_key`` string for ``reserved_output_key`` (there's no token to
    quote — the step's own declared name is the problem).
    """

    step_id: str
    raw: str
    issue_type: ReferenceIssueType


def validate_automation_references(
    steps: list[dict[str, Any]],
    edges: list[dict[str, Any]],
) -> list[ReferenceIssue]:
    """Classify every reference token across every step's ``params``.

    - ``unknown_reference``  — root is neither ``trigger``/``each`` nor any
      step's ``output_key`` anywhere in this automation.
    - ``forward_reference``  — root IS a real step ``output_key`` in this
      automation, but that step is not an ancestor of the referencing step
      (runs after it, or is unreachable/on a disconnected branch).
    - ``each_outside_loop``  — uses ``{each...}`` from a step that isn't
      nested inside a ``for_each``.
    - ``reserved_output_key`` — a step declares ``output_key`` as the
      reserved name ``"trigger"`` or ``"each"``, colliding with a built-in
      root. Flagged once per offending step, independent of what (if
      anything) references it.

    A clean graph returns ``[]``. Order is: reserved-name collisions first,
    then per-step reference issues in step order (steps in the order given).
    """
    issues: list[ReferenceIssue] = []

    known_output_keys = {s["output_key"] for s in steps if s.get("output_key")}

    for s in steps:
        if s.get("output_key") in RESERVED_ROOTS:
            issues.append(
                ReferenceIssue(
                    step_id=s["id"], raw=s["output_key"], issue_type="reserved_output_key"
                )
            )

    for s in steps:
        avail = available_roots(steps, edges, s["id"])
        for text in _iter_strings(s.get("params")):
            for ref in parse_references(text):
                if ref.root == "trigger":
                    continue  # always available
                if ref.root == "each":
                    if "each" not in avail:
                        issues.append(
                            ReferenceIssue(
                                step_id=s["id"], raw=ref.raw, issue_type="each_outside_loop"
                            )
                        )
                    continue
                if ref.root in known_output_keys:
                    if ref.root not in avail:
                        issues.append(
                            ReferenceIssue(
                                step_id=s["id"], raw=ref.raw, issue_type="forward_reference"
                            )
                        )
                    continue
                issues.append(
                    ReferenceIssue(step_id=s["id"], raw=ref.raw, issue_type="unknown_reference")
                )

    return issues


# --- Runtime substitution -----------------------------------------------------


def resolve(text: str, namespace: dict[str, Any]) -> str:
    """Substitute every ``{root.path}`` token in ``text`` against ``namespace``.

    ``namespace`` is run-scoped, built by the runner as it executes:
    ``{"trigger": {...}, "each": {...}, "<output_key>": {...}, ...}``.

    v1 substitution rules (documented choices):

    - A token whose root IS in ``namespace`` but whose dotted path hits a
      missing key/non-dict at any segment resolves to ``""`` (empty string)
      rather than raising or leaving the token literal. Rationale: a
      namespace value's exact shape is data-dependent (e.g. a webhook
      payload), so a step author who typos a path or references an
      optional field that happened not to be present should get a quiet
      blank rather than a crashed run.
    - A token whose root is NOT in ``namespace`` at all is left LITERAL
      (the raw ``{root.path}`` text is unchanged in the output). Rationale:
      this is the "shouldn't happen at runtime" case (validation is
      supposed to catch unknown/forward references before a run ever gets
      here) — leaving it visible is a louder, more debuggable signal than
      silently blanking it, and callers that DO want that case treated as
      an error can validate first via ``validate_automation_references``.
    - A resolved leaf that is a dict/list is stringified via ``str()``
      (matches Python's default ``dict``/``list`` repr) — v1 has no
      dedicated JSON-in-text convention.
    - A resolved leaf that is ``None`` resolves to ``""`` (same as a
      missing leaf).
    """

    def _sub(m: re.Match[str]) -> str:
        full = m.group(1)
        parts = full.split(".")
        root, path = parts[0], parts[1:]

        if root not in namespace:
            return m.group(0)  # unknown root: leave the token literal

        value: Any = namespace[root]
        for seg in path:
            if isinstance(value, dict) and seg in value:
                value = value[seg]
            else:
                return ""  # missing leaf: empty string

        if value is None:
            return ""
        if isinstance(value, str):
            return value
        return str(value)

    return _TOKEN_RE.sub(_sub, text)


def resolve_raw(text: str, namespace: dict[str, Any]) -> Any:
    """Resolve *text* against *namespace*, like ``resolve()``, but preserve
    the resolved value's NATIVE Python type when *text* is exactly one whole
    ``{root.path}`` token (no surrounding literal text).

    ``resolve()`` always returns a ``str`` — it works by ``re.sub``, which can
    only ever produce strings — which is exactly right for rendering a value
    into a larger template string, but wrong for a param that needs its
    referenced value's REAL type. The ``for_each`` step is the
    motivating case: its ``list_ref`` must resolve to an actual Python
    ``list`` to iterate over, not a stringified rendering of one (which could
    never be reliably told apart from a stringified non-list at all — see
    that step's ``list_ref`` validation).

    - *text* is NOT a single whole-string token (surrounding literal text, no
      token at all, or more than one token): falls back to ``resolve()``'s
      ordinary stringified behaviour.
    - the token's root is not in *namespace*: returns *text* itself
      UNCHANGED — the same "leave the literal visible" convention as
      ``resolve()``'s unknown-root case (nothing to re-derive via regex
      substitution here, since the whole text IS the token).
    - the dotted path hits a missing key or a non-dict segment: returns
      ``None`` — the raw-type analogue of ``resolve()``'s ``""`` for the same
      case.
    - otherwise: the resolved leaf's own type — list, dict, int, bool, str,
      ``None``, whatever it actually is — is returned AS-IS.
    """
    match = _TOKEN_RE.fullmatch(text)
    if match is None:
        return resolve(text, namespace)

    parts = match.group(1).split(".")
    root, path = parts[0], parts[1:]

    if root not in namespace:
        return text  # unknown root: leave literal, mirrors resolve()

    value: Any = namespace[root]
    for seg in path:
        if isinstance(value, dict) and seg in value:
            value = value[seg]
        else:
            return None  # missing leaf: the raw-type analogue of resolve()'s ""

    return value


# --- ORM adapter ---------------------------------------------------------------


def steps_edges_view(
    steps: Iterable[Any], edges: Iterable[Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build the plain (steps, edges) view directly from already-loaded ORM
    step/edge lists — the same shape ``graph_view`` builds from an
    ``Automation``'s ``.steps``/``.edges`` relationships, extracted out so a
    caller that has ALREADY loaded steps/edges via its own queries (rather
    than the relationship) can build this view without a second query or a
    relationship access that may not be eagerly loaded on that object.
    ``graph_view`` below is the only caller today (the composer's reference
    validator, a compose-time linting job — flagging an unwired/forward
    reference — that is unrelated to Chat Policy and always has been).
    ``graph_runner.run_graph`` was briefly a second caller, feeding a STATIC
    analysis of the graph's shape into the Chat Policy guard's provenance
    check; that whole provenance mechanism — its LIVE-namespace
    version included — was deleted outright in the rebuild that
    screens the ai_step's fully rendered prompt instead of inferring which
    part of it to defer (see ``ai_step_dispatch.py``'s module docstring's
    "Chat Policy" section), so ``run_graph`` no longer calls this function
    at all.
    """
    steps_list = [
        {
            "id": str(step.id),
            "output_key": step.output_key,
            "role": step.role,
            "container_step_id": str(step.container_step_id) if step.container_step_id else None,
            "params": step.params or {},
        }
        for step in steps
    ]
    edges_list = [
        {"from_step_id": str(edge.from_step_id), "to_step_id": str(edge.to_step_id)}
        for edge in edges
    ]
    return steps_list, edges_list


def graph_view(automation: Automation) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build the plain (steps, edges) view of an ``Automation`` ORM graph.

    The ONLY ORM-aware function in this module — everything above is a pure
    function over dicts/lists so it's testable without a DB. The runner
    and the Validate endpoint call this to get inputs for
    ``available_roots``/``validate_automation_references``. A thin wrapper
    over ``steps_edges_view`` (see that function for the direct-list variant
    a caller with already-loaded steps/edges can use instead).
    """
    return steps_edges_view(automation.steps, automation.edges)
