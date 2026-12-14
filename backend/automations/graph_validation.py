"""Whole-graph structural validator.

``validate_graph()`` is the SINGLE chokepoint for graph validation: it
checks a *candidate* graph (steps/edges/paths, not yet written) against
every integrity rule the engine (``backend.automations.graph_runner``)
and variable resolver (``backend.automations.variables``) assume hold —
reachability, DAG-ness, ``output_key`` rules, condition/``for_each`` shape —
and returns a flat list of field-addressable
``backend.schemas.automations.GraphValidationIssue``.

Two callers, one function, per the locked design:
  - ``backend.api.automations.save_automation_graph`` (``PUT
    /{id}/graph``, THIS change) calls it pre-write; any issue -> 422, nothing
    is written.
  - the "Validate" button (not yet built) calls it VERBATIM, pre-save, to
    preview problems without committing — this is why the function takes no
    ``AsyncSession``/automation id and does no I/O of its own: both callers
    load whatever DB state they need (here, just the referenced blocks) and
    hand it in as plain ``blocks_by_id``.

Deliberately NOT covered here (see ``backend.api.automations`` for where
each one actually lives, and why it can't live here):
  - ``block_id`` changing on an existing step ("identity abuse") — needs
    the automation's CURRENTLY STORED steps to detect a swap; this function
    only ever sees the candidate.
  - minting a webhook-trigger step's inbound credential — needs to know
    which steps are new vs. pre-existing (same reason as above), and is a
    persistence/minting concern, not a graph-shape one: a graph with two
    (or more) webhook triggers has always been perfectly well-formed here.
    **An earlier rule used to ALSO cap a save at introducing at most
    ONE new webhook-trigger step** (the response only had room for one
    inbound sidecar) — the maintainer's decision
    retired that cap: the response now carries a list
    (``AutomationOut.webhooks``), so a save may mint as many new webhook-
    trigger sidecars as the candidate graph declares. See
    ``backend.services.automation_graph._identity_and_mint_issues``'s own
    docstring for exactly where that minting (and the still-live sibling
    cap on outbound ``delivery/webhook`` steps, unaffected) lives.
  - a NEW step referencing a DISABLED admin block ("block_disabled") — needs
    new-vs-pre-existing membership again;
    scoped to new steps only so a stored step whose block was disabled
    *after* it was added can still be re-saved.
  - a NEW step referencing a block whose ``required_skill_id`` the CALLER
    cannot dispatch ("block_not_dispatchable") — needs the
    caller's identity and the same new-vs-pre-existing membership;
    admin blueprint authoring (``user_id=None``) is exempt.
  - a client-supplied NEW step/path id colliding with another automation's
    row ("step_id_collision"/"path_id_collision") —
    needs a DB existence check, which this pure candidate-only function
    deliberately does none of.
  - the DB CHECK grammar/reserved-name rule for ``output_key`` (mirrored
    here as a clean 422 instead of an ``IntegrityError``) and the
    ``uq_automation_steps_automation_output_key`` UNIQUE — mirrored, not
    bypassed: the DB CHECK/UNIQUE stay as the backstop.

Stable issue codes (never rename/reuse once shipped — the UI keys off
these for icons/copy)
----------------------------------------------------------------------
  Graph shape:
    unknown_block                 — step.block_id matches no loaded block.
    role_block_kind_mismatch      — step.role != its block's kind.
    invalid_role                  — step.role is not a real StepRole value.
    dangling_edge_endpoint        — an edge names a step id not in the payload.
    edge_self_loop                — an edge's from_step_id == to_step_id.
    cycle_detected                — the step/edge graph is not acyclic.
    step_not_reachable             — a non-trigger step has no path from any
                                     trigger (for_each body steps inherit
                                     their container's reachability).
    no_trigger_step                — the payload has no trigger-role step at
                                     all — nothing would
                                     ever run this automation.
    no_runnable_steps              — a trigger exists but every other step
                                     is absent — saving
                                     wipes the graph down to a trigger that
                                     runs nothing.
    duplicate_edge                 — the exact same (from, to, outcome_key)
                                     edge appears more than once in the
                                     payload (would
                                     otherwise hit
                                     ``uq_automation_edges_from_to_outcome``
                                     as a raw ``IntegrityError``).
  output_key:
    invalid_output_key_slug       — fails ``[A-Za-z0-9_]+`` or is a reserved
                                     root (``trigger``/``each``).
    duplicate_output_key          — two+ steps share one non-null output_key.
    missing_output_key_fan_in_source — a step feeding a >=2-source fan-in
                                     target has no output_key.
    missing_output_key_loop_sink  — a for_each body has >=2 sinks and one has
                                     no output_key (the E-rule extension).
  Reference validation (codes reused verbatim from
  ``backend.automations.variables.ReferenceIssueType``):
    unknown_reference / forward_reference / each_outside_loop /
    reserved_output_key
  condition steps:
    missing_condition_left_ref    — params.left_ref absent/blank.
    invalid_condition_operator    — params.operator missing or not in
                                     ``graph_runner.CONDITION_OPERATORS``.
    missing_condition_right       — params.right absent/blank and the
                                     operator isn't is_empty/non_empty.
    invalid_condition_regex       — operator == 'matches' and params.right
                                     is a literal (no ``{ref}`` tokens) that
                                     fails to compile as an RE2 pattern. A ``right``
                                     containing a reference is resolved at
                                     RUN time, so it can't be checked here —
                                     skipped, not flagged.
    missing_true_path             — no when='true' path row for this
                                     condition (required; false is optional).
    too_many_paths                — more than 2 path rows for one condition.
    duplicate_path_when           — two+ paths on one condition share a
                                     ``when`` value.
    invalid_path_when             — a path's ``when`` is not 'true'/'false'.
    duplicate_path_outcome_key    — two+ paths on one condition share an
                                     ``outcome_key``.
    path_condition_step_invalid   — path.condition_step_id doesn't name a
                                     payload step with role=condition.
    labelled_edge_not_from_condition — an edge has outcome_key set but its
                                     from_step isn't role=condition.
    edge_outcome_key_unknown      — a labelled edge's outcome_key matches no
                                     path of its condition (the composite-FK
                                     rule, checked pre-write).
  for_each:
    missing_for_each_list_ref     — params.list_ref absent/blank.
    nested_for_each               — a for_each is (transitively) contained
                                     in another for_each.
    containment_cycle             — a step's container_step_id chain cycles.
    invalid_container_reference   — container_step_id doesn't name a payload
                                     step with role=for_each.
    trigger_step_cannot_be_contained — a trigger step has container_step_id
                                     set (a trigger is always a root).
    edge_crosses_loop_boundary    — an edge connects a for_each body member
                                     to a step outside its body other than
                                     the loop node itself.
    invalid_item_cap              — a for_each step's params.item_cap is
                                     present but not a usable positive whole
                                     number (mirrors graph_runner's own
                                     never-raise coercion, just surfaced as
                                     an addressable issue instead of a
                                     silent runtime fallback).
  trigger/scheduled (reshaped,
  decision 2026-11-17 — ``cron`` + ``timezone`` replaced ``daily_at``):
    invalid_trigger_schedule      — a trigger/scheduled step's
                                     params.interval_seconds is present but
                                     does not coerce to a usable positive
                                     whole number (mirrors for_each's
                                     invalid_item_cap — same
                                     try_coerce_positive_int, same
                                     never-raise-at-validate-time
                                     philosophy), OR params.cron is not a
                                     5-field expression cronsim parses with
                                     at least one future occurrence, OR
                                     params.timezone is not a known IANA
                                     name or is set without a cron, OR
                                     params.daily_at is present at all (the
                                     retired key; the message names cron).
                                     All cron/timezone rules live in
                                     ``backend.schemas.cron_schedule``, the
                                     module the scheduler and the preview
                                     endpoint share. interval_seconds takes
                                     precedence over cron (mirrors
                                     scheduler._compute_next_run_at), so an
                                     invalid interval_seconds is flagged
                                     even when cron is well-formed. Also
                                     params.jitter_seconds set
                                     with interval_seconds or without a cron,
                                     or not a whole number from 60 to 43200
                                     smaller than the shortest gap between
                                     the cron's runs (the message names the
                                     largest spread allowed).
    missing_trigger_schedule      — neither params.interval_seconds nor
                                     params.cron is present — a
                                     scheduled trigger with no schedule key
                                     would never run (mirrors the
                                     no_runnable_steps rationale: catch a
                                     silent no-op at save time, not at the
                                     next scheduler tick). A webhook trigger
                                     carries no schedule keys at all and is
                                     untouched by this rule.

A clean graph returns ``[]``.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import TYPE_CHECKING
from uuid import UUID

import re2

from backend.automations.graph_runner import CONDITION_OPERATORS, try_coerce_positive_int
from backend.automations.variables import (
    RESERVED_ROOTS,
    parse_references,
    validate_automation_references,
)
from backend.db.constants import AutomationBlockSubtype, PathWhen, StepRole
from backend.schemas.automations import (
    GraphEdgeIn,
    GraphPathIn,
    GraphStepIn,
    GraphValidationEdgeRef,
    GraphValidationIssue,
)
from backend.schemas.cron_schedule import (
    DAILY_AT_RETIRED_MESSAGE,
    CronScheduleError,
    short_repr,
    validate_cron_schedule,
    validate_jitter,
)

if TYPE_CHECKING:
    from backend.db.models.automations import AutomationBlock

# Mirrors ``ck_automation_steps_output_key_slug`` (migration 0077) exactly —
# see that CHECK's comment in backend/db/models/automations.py. Kept as its
# own compiled pattern (not imported from backend.automations.variables,
# whose ``_TOKEN_RE`` matches a *reference token*, a different grammar unit)
# so this module has no import-time dependency beyond what it actually uses.
_OUTPUT_KEY_RE = re.compile(r"^[A-Za-z0-9_]+$")

_VALID_ROLES: frozenset[str] = frozenset(v.value for v in StepRole)
_VALID_WHENS: frozenset[str] = frozenset(v.value for v in PathWhen)


def scheduled_trigger_params_problem(params: dict) -> tuple[str, str] | None:
    """What is wrong with a scheduled trigger's params, or ``None``.

    Returns ``("invalid", message)`` or ``("missing", message)`` — the two
    ``backend.automations.graph_validation`` issue kinds
    (``invalid_trigger_schedule`` / ``missing_trigger_schedule``). Checked in
    the scheduler's own precedence: a retired ``daily_at``, a ``timezone``
    with no ``cron``, then ``interval_seconds`` (wins over ``cron``, valid or
    not), then ``cron``. Also the check every enable/PATCH write of trigger
    params runs, so a bad value is refused at save time, never mid-run.
    """
    if params.get("daily_at") is not None:
        return "invalid", DAILY_AT_RETIRED_MESSAGE
    cron = params.get("cron")
    timezone = params.get("timezone")
    jitter = params.get("jitter_seconds")
    if timezone is not None and cron is None:
        return "invalid", "timezone is only valid together with cron."
    raw_interval = params.get("interval_seconds")
    if jitter is not None and (raw_interval is not None or cron is None):
        return (
            "invalid",
            "jitter_seconds (a random spread after the cron time) is only valid together "
            "with cron, not with interval_seconds.",
        )
    if raw_interval is not None:
        if try_coerce_positive_int(raw_interval) is None:
            return (
                "invalid",
                f"interval_seconds {short_repr(raw_interval)} is not a usable "
                "positive whole number.",
            )
        return None
    if cron is not None:
        try:
            validate_cron_schedule(cron, timezone)
            if jitter is not None:
                validate_jitter(cron, timezone, jitter)
        except CronScheduleError as exc:
            return "invalid", str(exc)
        return None
    return (
        "missing",
        "A scheduled trigger must set params.interval_seconds or params.cron, "
        "or it would never run.",
    )


def _issue(
    code: str,
    message: str,
    *,
    step_id: UUID | None = None,
    edge: GraphEdgeIn | None = None,
    path_id: UUID | None = None,
) -> GraphValidationIssue:
    edge_ref = (
        GraphValidationEdgeRef(
            from_step_id=edge.from_step_id,
            to_step_id=edge.to_step_id,
            outcome_key=edge.outcome_key,
        )
        if edge is not None
        else None
    )
    return GraphValidationIssue(
        code=code, message=message, step_id=step_id, edge=edge_ref, path_id=path_id
    )


def _well_formed_edges(
    steps_by_id: dict[UUID, GraphStepIn], edges: list[GraphEdgeIn]
) -> tuple[list[GraphEdgeIn], list[GraphValidationIssue]]:
    """Split *edges* into (well-formed, issues) — dangling-endpoint and
    self-loop edges are reported but excluded from every subsequent
    structural pass (reachability/cycle/condition/loop-boundary), which all
    assume both endpoints resolve."""
    ok: list[GraphEdgeIn] = []
    issues: list[GraphValidationIssue] = []
    for edge in edges:
        missing = [sid for sid in (edge.from_step_id, edge.to_step_id) if sid not in steps_by_id]
        if missing:
            issues.append(
                _issue(
                    "dangling_edge_endpoint",
                    f"Edge references step id(s) {missing} that are not in this payload.",
                    edge=edge,
                )
            )
            continue
        if edge.from_step_id == edge.to_step_id:
            issues.append(
                _issue(
                    "edge_self_loop",
                    "An edge cannot connect a step to itself.",
                    edge=edge,
                    step_id=edge.from_step_id,
                )
            )
            continue
        ok.append(edge)
    return ok, issues


def _detect_cycle(steps_by_id: dict[UUID, GraphStepIn], edges: list[GraphEdgeIn]) -> UUID | None:
    """Kahn's algorithm over the full (steps, well-formed edges) graph —
    mirrors ``graph_runner._topological_order``'s cycle detection, but over
    every step up front rather than a reachable subgraph (a candidate graph
    must be acyclic everywhere, not just on the taken path). Returns one
    step id known to be inside a cycle, or ``None`` if acyclic."""
    adjacency: dict[UUID, list[UUID]] = defaultdict(list)
    in_degree: dict[UUID, int] = dict.fromkeys(steps_by_id, 0)
    for edge in edges:
        adjacency[edge.from_step_id].append(edge.to_step_id)
        in_degree[edge.to_step_id] += 1

    ready = sorted((sid for sid, deg in in_degree.items() if deg == 0), key=str)
    visited = 0
    while ready:
        ready.sort(key=str)
        cur = ready.pop(0)
        visited += 1
        for nxt in adjacency.get(cur, ()):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)

    if visited == len(steps_by_id):
        return None
    # Any step never reached (in_degree never dropped to 0) is inside (or
    # downstream of) a cycle — return the smallest for a stable pick.
    remaining = sorted((sid for sid, deg in in_degree.items() if deg > 0), key=str)
    return remaining[0] if remaining else None


def _container_chain(step_id: UUID, steps_by_id: dict[UUID, GraphStepIn]) -> list[UUID]:
    """Walk ``container_step_id`` from *step_id* upward, stopping at the
    first repeat (cycle-safe by construction — mirrors
    ``graph_runner._detect_containment_cycle``'s per-start visited set)."""
    chain: list[UUID] = []
    visited: set[UUID] = set()
    current = steps_by_id[step_id].container_step_id
    while current is not None and current not in visited:
        chain.append(current)
        visited.add(current)
        step = steps_by_id.get(current)
        current = step.container_step_id if step is not None else None
    return chain


def _compute_reachable(steps_by_id: dict[UUID, GraphStepIn], edges: list[GraphEdgeIn]) -> set[UUID]:
    """Every step reachable from some trigger. Direct BFS forward over
    *edges*, THEN extended so a for_each body step inherits its (transitive)
    container's reachability — a body step has no edge connecting it to
    anything outside its loop under the engine's dispatch model (see
    ``graph_runner``'s module docstring), so plain edge-reachability alone
    would flag every legitimate loop body as unreachable. Mirrors the
    ``packages/chat-ui`` Board's own "body inherits container membership"
    rule for the same underlying
    reason."""
    adjacency: dict[UUID, list[UUID]] = defaultdict(list)
    for edge in edges:
        adjacency[edge.from_step_id].append(edge.to_step_id)

    reachable: set[UUID] = {sid for sid, s in steps_by_id.items() if s.role == StepRole.TRIGGER}
    stack = list(reachable)
    while stack:
        cur = stack.pop()
        for nxt in adjacency.get(cur, ()):
            if nxt not in reachable:
                reachable.add(nxt)
                stack.append(nxt)

    changed = True
    while changed:
        changed = False
        for sid, _step in steps_by_id.items():
            if sid in reachable:
                continue
            for ancestor_id in _container_chain(sid, steps_by_id):
                ancestor = steps_by_id.get(ancestor_id)
                if (
                    ancestor_id in reachable
                    and ancestor is not None
                    and ancestor.role == StepRole.FOR_EACH
                ):
                    reachable.add(sid)
                    changed = True
                    break
    return reachable


def validate_graph(
    steps: list[GraphStepIn],
    edges: list[GraphEdgeIn],
    paths: list[GraphPathIn],
    blocks_by_id: dict[UUID, AutomationBlock],
) -> list[GraphValidationIssue]:
    """Validate a candidate automation graph. Returns ``[]`` when clean.

    See the module docstring for the full rule/code table and for what is
    deliberately OUT of scope here (identity-abuse / new-webhook-trigger
    cap — both live in ``backend.api.automations.save_automation_graph``,
    which needs the automation's CURRENTLY STORED steps to detect them).
    """
    issues: list[GraphValidationIssue] = []
    steps_by_id: dict[UUID, GraphStepIn] = {s.id: s for s in steps}

    # --- graph-wide: a trigger must exist, and it must have something to run
    # — without this, an all-conditions-pass empty/trigger-only save 200s and
    # the runner bricks the automation at its next tick instead of the
    # composer catching it at save time. No step_id: this is a property of the whole payload, not
    # any one step.
    trigger_steps = [s for s in steps if s.role == StepRole.TRIGGER]
    if not trigger_steps:
        issues.append(
            _issue(
                "no_trigger_step",
                "This automation has no trigger step — nothing would ever run it.",
            )
        )
    elif not any(s.role != StepRole.TRIGGER for s in steps):
        issues.append(
            _issue(
                "no_runnable_steps",
                "This automation has a trigger but no steps after it to run.",
            )
        )

    # --- per-step: role validity + block existence/kind agreement -----------
    for step in steps:
        if step.role not in _VALID_ROLES:
            issues.append(
                _issue(
                    "invalid_role",
                    f"Step role {step.role!r} is not a recognised automation step role.",
                    step_id=step.id,
                )
            )
            continue  # nothing else here is safe to check against a bogus role
        block = blocks_by_id.get(step.block_id)
        if block is None:
            issues.append(
                _issue(
                    "unknown_block",
                    f"Step references block {step.block_id}, which does not exist.",
                    step_id=step.id,
                )
            )
        elif block.kind != step.role:
            issues.append(
                _issue(
                    "role_block_kind_mismatch",
                    f"Step role {step.role!r} does not match its block's kind {block.kind!r}.",
                    step_id=step.id,
                )
            )

    # --- trigger/scheduled: params.interval_seconds/cron/timezone well-formed
    # (closes the ledgered "int('')" class; see the
    # module docstring's rule table for the full rationale). Only a
    # trigger-role step whose resolved block is trigger/scheduled is
    # checked — a trigger/webhook step's params carry no schedule keys at
    # all and are untouched by this rule.
    for step in steps:
        if step.role != StepRole.TRIGGER:
            continue
        block = blocks_by_id.get(step.block_id)
        if block is None or block.subtype != AutomationBlockSubtype.SCHEDULED:
            continue
        problem = scheduled_trigger_params_problem(step.params)
        if problem is not None:
            kind, message = problem
            issues.append(
                _issue(
                    "missing_trigger_schedule" if kind == "missing" else "invalid_trigger_schedule",
                    message,
                    step_id=step.id,
                )
            )

    # --- edges: dangling endpoints / self-loops, then everything else over
    # only the well-formed subset -------------------------------------------
    ok_edges, edge_issues = _well_formed_edges(steps_by_id, edges)
    issues.extend(edge_issues)

    # Exact-duplicate edges — the same (from, to,
    # outcome_key) row wired twice would otherwise hit
    # ``uq_automation_edges_from_to_outcome`` as a raw ``IntegrityError`` ->
    # 500 on write. Checked over `ok_edges` (not the raw payload): a
    # dangling/self-loop duplicate is already reported by
    # ``_well_formed_edges`` and never reaches the insert this guards
    # against.
    edge_occurrences: dict[tuple[UUID, UUID, str | None], list[GraphEdgeIn]] = defaultdict(list)
    for edge in ok_edges:
        edge_occurrences[(edge.from_step_id, edge.to_step_id, edge.outcome_key)].append(edge)
    for dupes in edge_occurrences.values():
        if len(dupes) > 1:
            for edge in dupes:
                issues.append(
                    _issue(
                        "duplicate_edge",
                        "This exact edge (same from_step_id/to_step_id/outcome_key) appears "
                        "more than once in this payload.",
                        edge=edge,
                    )
                )

    cycle_step_id = _detect_cycle(steps_by_id, ok_edges)
    if cycle_step_id is not None:
        issues.append(
            _issue(
                "cycle_detected",
                "The automation graph contains a cycle.",
                step_id=cycle_step_id,
            )
        )

    reachable = _compute_reachable(steps_by_id, ok_edges)
    for step in steps:
        if step.role != StepRole.TRIGGER and step.id not in reachable:
            issues.append(
                _issue(
                    "step_not_reachable",
                    "This step is not reachable from any trigger.",
                    step_id=step.id,
                )
            )

    # --- output_key: slug grammar, uniqueness, fan-in / loop-sink required --
    output_key_owners: dict[str, list[UUID]] = defaultdict(list)
    for step in steps:
        if step.output_key is None:
            continue
        if not _OUTPUT_KEY_RE.match(step.output_key) or step.output_key in RESERVED_ROOTS:
            issues.append(
                _issue(
                    "invalid_output_key_slug",
                    f"output_key {step.output_key!r} must match [A-Za-z0-9_]+ and must "
                    "not be a reserved name (trigger/each).",
                    step_id=step.id,
                )
            )
        output_key_owners[step.output_key].append(step.id)
    for key, owners in output_key_owners.items():
        if len(owners) > 1:
            for owner_id in owners:
                issues.append(
                    _issue(
                        "duplicate_output_key",
                        f"output_key {key!r} is used by more than one step in this automation.",
                        step_id=owner_id,
                    )
                )

    incoming_sources: dict[UUID, set[UUID]] = defaultdict(set)
    for edge in ok_edges:
        incoming_sources[edge.to_step_id].add(edge.from_step_id)
    fan_in_sources: set[UUID] = set()
    for _target_id, sources in incoming_sources.items():
        if len(sources) >= 2:
            fan_in_sources.update(sources)
    for source_id in fan_in_sources:
        source_step = steps_by_id.get(source_id)
        if source_step is not None and not source_step.output_key:
            issues.append(
                _issue(
                    "missing_output_key_fan_in_source",
                    "This step feeds a fan-in target (2+ live inputs) and must set an "
                    "output_key so the merged result is keyed meaningfully.",
                    step_id=source_id,
                )
            )

    # --- for_each: list_ref / item_cap / nesting / containment cycles /
    # container references / loop-boundary edges / multi-sink output_key ----
    body_ids_by_loop: dict[UUID, set[UUID]] = defaultdict(set)
    for step in steps:
        if step.container_step_id is not None:
            body_ids_by_loop[step.container_step_id].add(step.id)

    for step in steps:
        if step.role == StepRole.TRIGGER and step.container_step_id is not None:
            issues.append(
                _issue(
                    "trigger_step_cannot_be_contained",
                    "A trigger step cannot be nested inside a for_each — it is always a root.",
                    step_id=step.id,
                )
            )
        if step.container_step_id is not None:
            container = steps_by_id.get(step.container_step_id)
            if container is None or container.role != StepRole.FOR_EACH:
                issues.append(
                    _issue(
                        "invalid_container_reference",
                        f"container_step_id {step.container_step_id} does not reference a "
                        "for_each step in this payload.",
                        step_id=step.id,
                    )
                )

        if step.role != StepRole.FOR_EACH:
            continue

        list_ref = step.params.get("list_ref")
        if not isinstance(list_ref, str) or not list_ref.strip():
            issues.append(
                _issue(
                    "missing_for_each_list_ref",
                    "A for_each step must set params.list_ref.",
                    step_id=step.id,
                )
            )
        item_cap = step.params.get("item_cap")
        if "item_cap" in step.params and try_coerce_positive_int(item_cap) is None:
            issues.append(
                _issue(
                    "invalid_item_cap",
                    f"item_cap {item_cap!r} is not a usable positive whole number.",
                    step_id=step.id,
                )
            )

        if any(
            steps_by_id[ancestor_id].role == StepRole.FOR_EACH
            for ancestor_id in _container_chain(step.id, steps_by_id)
            if ancestor_id in steps_by_id
        ):
            issues.append(
                _issue(
                    "nested_for_each",
                    "This for_each is nested inside another for_each's body, which is not "
                    "supported.",
                    step_id=step.id,
                )
            )

        body_ids = body_ids_by_loop.get(step.id, set())
        sinks = [
            sid
            for sid in body_ids
            if not any(e.to_step_id in body_ids for e in ok_edges if e.from_step_id == sid)
        ]
        if len(sinks) >= 2:
            for sink_id in sinks:
                sink_step = steps_by_id.get(sink_id)
                if sink_step is not None and not sink_step.output_key:
                    issues.append(
                        _issue(
                            "missing_output_key_loop_sink",
                            "This loop body has multiple sinks and must set an output_key "
                            "so each iteration's merged result is keyed meaningfully.",
                            step_id=sink_id,
                        )
                    )

    # containment cycles — checked once per step, over the WHOLE payload (a
    # cycle need not involve a for_each at all to be malformed).
    seen_cycle_roots: set[UUID] = set()
    for step in steps:
        if step.container_step_id is None:
            continue
        chain = _container_chain(step.id, steps_by_id)
        if step.id in chain and step.id not in seen_cycle_roots:
            seen_cycle_roots.add(step.id)
            issues.append(
                _issue(
                    "containment_cycle",
                    "This step's container_step_id chain cycles back on itself.",
                    step_id=step.id,
                )
            )

    # edges that cross a loop-body boundary other than to/from the loop node.
    #
    # Deliberately ASYMMETRIC: only loop -> body is
    # allowed here (the loop step fanning out into its own body). body ->
    # loop is NOT allowed, even though it reads like the mirror image of the
    # same rule — the engine does not tolerate it.
    # ``graph_runner._run_for_each_loop`` BFSes forward from every body
    # member over ALL edges to find anything escaping the body boundary
    # (its "fix 5" — catching for_each nesting wired via an edge instead of
    # ``container_step_id``); an edge from a body step back to the loop
    # step itself lands exactly on that BFS (the loop step's role IS
    # for_each and it is NOT in ``body_ids``), so it is classified as a
    # nested loop and raised as ``AutomationGraphUnsupportedError`` on
    # every run, not replayed as "loop finished an iteration". A validator
    # that accepted this shape would pass a graph the engine then fails on
    # every run.
    for edge in ok_edges:
        from_container = steps_by_id[edge.from_step_id].container_step_id
        to_container = steps_by_id[edge.to_step_id].container_step_id
        if from_container == to_container:
            continue
        if to_container is not None and edge.from_step_id == to_container:
            continue
        issues.append(
            _issue(
                "edge_crosses_loop_boundary",
                "This edge crosses a for_each body boundary — it must stay inside the "
                "loop body or connect directly to/from the loop step itself.",
                edge=edge,
            )
        )

    # --- condition steps: params, path completeness, labelled-edge integrity
    paths_by_condition: dict[UUID, list[GraphPathIn]] = defaultdict(list)
    for path in paths:
        paths_by_condition[path.condition_step_id].append(path)

    for step in steps:
        if step.role != StepRole.CONDITION:
            continue
        params = step.params
        left_ref = params.get("left_ref")
        operator = params.get("operator")
        right = params.get("right")
        if not isinstance(left_ref, str) or not left_ref.strip():
            issues.append(
                _issue(
                    "missing_condition_left_ref",
                    "A condition step must set params.left_ref.",
                    step_id=step.id,
                )
            )
        if not isinstance(operator, str) or operator not in CONDITION_OPERATORS:
            issues.append(
                _issue(
                    "invalid_condition_operator",
                    f"operator {operator!r} must be one of {sorted(CONDITION_OPERATORS)}.",
                    step_id=step.id,
                )
            )
        elif operator not in ("is_empty", "non_empty") and (
            not isinstance(right, str) or not right.strip()
        ):
            issues.append(
                _issue(
                    "missing_condition_right",
                    f"operator {operator!r} requires params.right.",
                    step_id=step.id,
                )
            )
        elif (
            operator == "matches"
            and isinstance(right, str)
            and right.strip()
            and not parse_references(right)
        ):
            # A `right` with no `{ref}` tokens is a literal RE2 pattern by
            # the time it reaches graph_runner._evaluate_predicate — check
            # it compiles now rather than letting a bad pattern surface only
            # when the automation actually fires. A
            # `right` containing a reference resolves at RUN time against
            # the trigger/step namespace, so its final pattern text isn't
            # known here — skip it, don't guess.
            try:
                re2.compile(right)
            except re2.error as exc:
                issues.append(
                    _issue(
                        "invalid_condition_regex",
                        f"params.right {right!r} is not a valid RE2 pattern: {exc}",
                        step_id=step.id,
                    )
                )

    # Every condition-role step needs checking, even one with ZERO path rows
    # at all (that's exactly the missing_true_path case) — so the id set
    # iterated here is every condition step UNION every condition_step_id a
    # path claims to belong to (which may name something that isn't even a
    # condition step, or doesn't exist — path_condition_step_invalid), not
    # just `paths_by_condition`'s keys (which a zero-path condition would
    # never appear in).
    condition_and_claimed_ids = {s.id for s in steps if s.role == StepRole.CONDITION} | set(
        paths_by_condition
    )
    for condition_id in condition_and_claimed_ids:
        condition_paths = paths_by_condition.get(condition_id, [])
        condition_step = steps_by_id.get(condition_id)
        if condition_step is None or condition_step.role != StepRole.CONDITION:
            for path in condition_paths:
                issues.append(
                    _issue(
                        "path_condition_step_invalid",
                        f"condition_step_id {condition_id} does not reference a condition "
                        "step in this payload.",
                        step_id=condition_id,
                        path_id=path.id,
                    )
                )
            continue

        if len(condition_paths) > 2:
            for path in condition_paths:
                issues.append(
                    _issue(
                        "too_many_paths",
                        "A condition step may have at most 2 outcome paths (true/false).",
                        step_id=condition_id,
                        path_id=path.id,
                    )
                )

        whens_seen: dict[str, list[GraphPathIn]] = defaultdict(list)
        outcome_keys_seen: dict[str, list[GraphPathIn]] = defaultdict(list)
        for path in condition_paths:
            if path.when not in _VALID_WHENS:
                issues.append(
                    _issue(
                        "invalid_path_when",
                        f"when {path.when!r} must be one of {sorted(_VALID_WHENS)}.",
                        step_id=condition_id,
                        path_id=path.id,
                    )
                )
            else:
                whens_seen[path.when].append(path)
            outcome_keys_seen[path.outcome_key].append(path)

        for when_value, dupes in whens_seen.items():
            if len(dupes) > 1:
                for path in dupes:
                    issues.append(
                        _issue(
                            "duplicate_path_when",
                            f"This condition already has a when={when_value!r} path.",
                            step_id=condition_id,
                            path_id=path.id,
                        )
                    )
        for outcome_key, dupes in outcome_keys_seen.items():
            if len(dupes) > 1:
                for path in dupes:
                    issues.append(
                        _issue(
                            "duplicate_path_outcome_key",
                            f"outcome_key {outcome_key!r} is used by more than one path on "
                            "this condition.",
                            step_id=condition_id,
                            path_id=path.id,
                        )
                    )

        if PathWhen.TRUE.value not in whens_seen:
            issues.append(
                _issue(
                    "missing_true_path",
                    "A condition step must have a when='true' outcome path.",
                    step_id=condition_id,
                )
            )

    for edge in ok_edges:
        from_step = steps_by_id[edge.from_step_id]
        if edge.outcome_key is None:
            continue
        if from_step.role != StepRole.CONDITION:
            issues.append(
                _issue(
                    "labelled_edge_not_from_condition",
                    "Only an edge leaving a condition step may carry an outcome_key.",
                    edge=edge,
                    step_id=edge.from_step_id,
                )
            )
            continue
        known_outcomes = {p.outcome_key for p in paths_by_condition.get(edge.from_step_id, [])}
        if edge.outcome_key not in known_outcomes:
            issues.append(
                _issue(
                    "edge_outcome_key_unknown",
                    f"outcome_key {edge.outcome_key!r} does not match any outcome path of "
                    "this condition step.",
                    edge=edge,
                    step_id=edge.from_step_id,
                )
            )

    # --- Reference validation (unknown/forward/each-outside-loop/reserved
    # output_key) — reuse the shared resolver verbatim over the candidate's
    # own plain-dict shape (this module never imports the ORM). ---------------
    ref_steps = [
        {
            "id": str(s.id),
            "output_key": s.output_key,
            "role": s.role,
            "container_step_id": str(s.container_step_id) if s.container_step_id else None,
            "params": s.params,
        }
        for s in steps
    ]
    ref_edges = [
        {"from_step_id": str(e.from_step_id), "to_step_id": str(e.to_step_id)} for e in ok_edges
    ]
    for ref_issue in validate_automation_references(ref_steps, ref_edges):
        issues.append(
            _issue(
                ref_issue.issue_type,
                f"{ref_issue.issue_type}: {ref_issue.raw!r}",
                step_id=UUID(ref_issue.step_id),
            )
        )

    return issues


__all__ = ["validate_graph"]
