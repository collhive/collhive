"""DAG executor for automations.

**THE live execution engine.** ``run_graph`` is the
ONLY code path that actually runs a live automation — ``run_automation``
(``backend/automations/runner.py``) resolves the fired trigger step and
runs the structural check, then delegates here for everything else. The
scheduler, manual "Run now", and webhook deliveries all reach this
module through that one entry point (see ``run_automation``'s docstring). The
old role+position linear loop this module was built to eventually replace no
longer exists.

What this module does
----------------------
``run_graph()`` executes an automation's ``automation_edges`` DAG (schema;
variable resolver) rooted at a single fired trigger step:

1. **Topological execution** — a step runs only after every upstream step
   feeding it has completed (Kahn's algorithm over the subgraph reachable
   from the root). The DB only forbids SELF-loops, so a cycle is storable:
   an unprocessable cycle is detected here and fails the run loudly rather
   than silently skipping the steps it contains.
2. **Variable resolution** — before dispatching a step, the run namespace
   (``{"trigger": <root trigger context>}`` plus each completed ancestor's
   result keyed by its ``output_key``) is used to resolve ``{root.path}``
   tokens in the step's params via ``backend.automations.variables.resolve``.
3. **Condition → path selection** — a ``condition/expression`` step evaluates
   ``{left_ref} <operator> {right}`` via the resolver + an app-layer operator
   allowlist (``CONDITION_OPERATORS`` — never ``eval``/``exec``), then only
   edges carrying the winning ``outcome_key`` are followed; steps reachable
   only via the losing branch are pruned (never run).
4. **Fan-in** — a step with N incoming (active) edges receives its upstream
   results as a dict keyed by each predecessor's ``output_key``. A step with exactly ONE active
   incoming edge receives that
   predecessor's raw result directly (not wrapped in a dict) — this is what
   keeps a backfilled single-path graph (no ``output_key``
   needed) behaviourally identical to the old linear runner's "the next
   delivery gets the last ai_step's raw response" behaviour.
5. **N deliveries** — every reached delivery step executes.
6. **The read-only autonomy ceiling fires on EVERY ai_step** — ``run_graph``
   itself wraps each ai_step dispatch in ``ceiling_context(ceiling)`` (not
   left to whichever ``step_executor`` is plugged in), so the invariant holds
   structurally regardless of which executor runs the step. See the
   ``step_executor`` parameter below.
7. **``for_each`` execution** — a ``for_each`` node resolves
   its ``list_ref`` param (resolver, type-preserving via
   ``variables.resolve_raw``: only a genuine ``list`` is
   accepted; an empty list is legitimate and runs zero iterations, anything
   else — an unsubstituted literal, ``None``, a dict, or a **string** —
   fails the run loudly, naming only the resolved TYPE, never the value),
   applies the effective item cap (``min(user item_cap ??
   block default_item_cap, block hard_ceiling)``, clamping/truncating with a
   WARN rather than silently), then dispatches its **body** (the steps whose
   ``container_step_id`` is that node, ordered among themselves by the same
   edge topology) once per item with ``namespace["each"]`` bound to the
   item. The read-only ceiling fires on EVERY ai_step in EVERY iteration —
   never hoisted out of the loop (a load-bearing safety invariant).
   The loop's result is an ORDERED LIST, one entry per
   iteration — that iteration's terminal body step result, or (multiple
   sinks) a dict keyed by ``output_key`` (the fan-in shape, reused
   verbatim — see ``_shape_fan_in``). A body sink pruned on EVERY branch
   (e.g. a condition that never takes a "yes" edge) legitimately produces
   ``None`` for that iteration — the "one entry per iteration"
   still holds, it's just an entry with nothing in it; a downstream
   delivery reached with an empty or all-``None`` list is skipped rather
   than sent literal junk like ``"[None, None, None]"`` — see
   ``_is_no_result``. **A single iteration's
   failure does NOT fail the run** (a deliberate carve-out
   from the error matrix: iterations are independent) — it contributes a
   GENERIC, user-safe error entry to the result list (never the raised
   exception's class name — that is DELIVERED content, not a log line; see
   ``AUTOMATION_LOOP_ITEM_ERROR_MARKER``, fix 4) and logs a WARNING (which
   DOES keep the real class name); only if EVERY iteration fails does the
   whole run fail (``AutomationLoopAllIterationsFailedError`` — a
   zero-iteration empty-list run is NOT this case). **This absorption is
   NOT unconditional** (``UndeclaredToolError``
   added; ``RBACDeniedError`` added;
   ``SkillUnavailableError`` added):
   ``AutonomyCeilingError``,
   ``OAuthConsentRequired``, ``_UnattendedRunNeedsAttention``,
   ``UndeclaredToolError``, ``RBACDeniedError``, and ``SkillUnavailableError``
   describe the RUN, the
   ACCOUNT, or a SAFETY BOUNDARY — not this item — so they ESCAPE
   the per-iteration catch and are handled by the SAME error-matrix branches
   (section 8, below) a non-loop step raising them would hit; only
   ``LLMTransientError`` and any other unexpected ``Exception`` are absorbed
   as a per-item failure (see ``_run_for_each_loop``'s per-iteration
   try/except for the exact escape/absorb split). **Nested ``for_each``
   (a loop reachable inside another loop's body — via ``container_step_id``
   OR via an edge from a body member, fix 5) is still rejected** —
   ``{each.*}`` can't disambiguate inner from outer under nesting, and caps
   would multiply — via the same
   ``AutomationGraphUnsupportedError`` used for the old blanket
   rejection. A **containment cycle** (a step whose ``container_step_id``
   chain — directly or via intermediate containers — returns to itself,
   fix 5) is a different malformed shape that silently orphans every step
   in it under this container-driven dispatch model; it is rejected up
   front, for the whole automation, via ``AutomationGraphMalformedError``
   (see ``_detect_containment_cycle``).
8. **Error matrix** (identical to ``runner.py``'s, preserved by
   reusing its exception types): ``OAuthConsentRequired`` →
   ``paused_reconsent`` (+ notify, no reschedule); ``AutonomyCeilingError`` →
   graceful "couldn't complete" message; ``UndeclaredToolError`` → the same graceful "couldn't
   complete" shape as
   ``AutonomyCeilingError`` — both are a per-call safety-chokepoint denial,
   not a run-level failure, and the automation stays active;
   ``RBACDeniedError`` (the ``library_skill``
   pinned-skill persona gate in ``ai_step_dispatch.py``, or a per-call
   ``check_access`` denial incl. ``ProfileDeniedError``, or
   ``BlueprintNotOfferedError``, raised by ``run_graph`` itself when no
   connected persona offers an admin blueprint's owner the blueprint any
   more) → names the denied skill (or the blueprint rule) and the remedy,
   but **unlike** the two branches just above, sets ``status='error'`` — a
   missing persona connection (or a security-profile denial) will not
   self-heal, so (unlike a ceiling denial, which can be transient across a
   branching graph) leaving the automation active would only reschedule
   the identical denial forever; matches the clarification/misconfigured
   precedent instead. ``SkillUnavailableError`` (the
   ``enabled``-axis gate in ``ai_step_dispatch.py``, checked before the
   RBAC gate above) → the same ``status='error'`` shape as
   ``RBACDeniedError`` and for the same reason (a disabled skill/persona
   will not self-heal on the next tick either), but names a DIFFERENT
   remedy — re-enabling the skill/persona, not connecting the owner to a
   persona — and fires for every user connected to that persona, not this
   owner's access specifically. The
   governing principle both of these enforce (maintainer):
   **an automation can never reach a capability the user couldn't reach
   themselves in chat, and may reach less.**
   ``CredentialRequired`` (a `credential_scope=per_user`
   static-credential MCP server with no credential stored for this
   automation's owner) is deliberately in the "anything else" bucket
   below, not its own branch: unlike OAuth, there is no pause-for-consent
   UX for automations yet, so it surfaces as an ordinary
   ``status='error'`` run failure with a sanitized ``last_error`` — see
   ARCHITECTURE.md's Static Credential Auth section for the documented
   gap. It IS, however, added to the `for_each` per-iteration carve-out
   tuple below so a loop body doesn't silently
   reclassify it as "item N failed" instead of escaping to this matrix.
   ``AutomationGraphUnsupportedError``
   → graceful "nested loop not supported" message;
   ``AutomationLoopListRefError`` (a genuine-list check) → ``status='error'``
   naming the loop step + resolved type, never the value;
   ``AutomationLoopAllIterationsFailedError`` (the guard) →
   ``status='error'``; anything else → ``status='error'`` + a **sanitized**
   ``last_error`` (never the raw exception). No partial-success /
   continue-on-error at the RUN level — a for_each loop's own iterations are
   the sole, deliberate exception.

Reuse over duplication
-----------------------
Per-step dispatch primitives are IMPORTED from ``runner.py``, not
reimplemented: ``_execute_ai_step`` (ai_step: persist prompt, call the
Supervisor under the ceiling, write audit, classify, raise-on-needs-
attention, monitoring record — extracted from the linear loop as a pure
refactor in this same change), ``_render_prompt`` (block ``prompt_template``
substitution), ``_get_or_create_conversation``/``_resolve_delivery_conversation``
(monitoring / delivery conversation resolution), ``_deliver_message``/
``_deliver_webhook`` (delivery dispatch), and ``_UnattendedRunNeedsAttention``
(the clarification/policy-block control-flow signal). ``run_automation``
itself is untouched — the linear loop still calls the same helpers directly,
unchanged in behaviour (see that module's docstring + its tests).

Testability
-----------
``step_executor`` is the ONLY thing tests need to fake to drive constructed
graphs with no LLM calls: it stands in for "dispatch this ai_step / delivery
step and return its result", called as
``await step_executor(ctx, step, resolved_params, upstream)`` for every
reached ``action``/``delivery`` step. ``condition``/``trigger`` steps are
NEVER routed through it — path selection and the root trigger's context are
pure engine logic (resolver + operator allowlist), not "dispatch".
"""

from __future__ import annotations

import asyncio
import logging
import string
import time
from collections import defaultdict
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import re2

from backend.activity.holder import Holder, HolderKind, holder_scope
from backend.agents.automation_ctx import AutomationStepScope, automation_step_ctx, ceiling_context
from backend.agents.exceptions import (
    AutomationBrokenStepError,
    AutomationPersonaUnreachableError,
    NoRunPersonaError,
    PersonaDoesNotOfferSkillError,
    PersonalSkillDormantError,
    PersonaToolNotAttachedError,
    ProfileDeniedError,
    RBACDeniedError,
    SkillUnavailableError,
)
from backend.agents.groups.base import AutonomyCeilingError, UndeclaredToolError
from backend.agents.llm import CutOff, LLMTransientError
from backend.agents.tool_limits import rejected_services_scope
from backend.automations import variables
from backend.automations.rerun import (
    DELIVERY_CHAT_WRITE_LABEL,
    DELIVERY_WEBHOOK_WRITE_LABEL,
    RERUN_CONTINUE,
    RERUN_RETRY,
    FailedStep,
    RerunPlan,
    RerunRefusedError,
    RunRecord,
    StepRecord,
)
from backend.automations.run_failure import run_error_code
from backend.automations.runner import (
    _deliver_message,
    _deliver_webhook,
    _execute_ai_step,
    _get_or_create_conversation,
    _pin_delivery_persona,
    _render_prompt,
    _resolve_delivery_conversation,
    _UnattendedRunNeedsAttention,
)
from backend.constants import (
    AUTOMATION_CANCELLED_ERROR_MESSAGE,
    AUTOMATION_CONTEXT_TOO_LONG_MESSAGE,
    AUTOMATION_GENERIC_ERROR_MESSAGE,
    AUTOMATION_LOOP_ITEM_ERROR_MARKER,
    AUTOMATION_MODEL_REFUSED_MESSAGE,
    DEFAULT_AUTOMATION_LOOP_HARD_CEILING,
    DEFAULT_AUTOMATION_LOOP_ITEM_CAP,
    RUN_CUT_OFF_DELIVERY_NOTE,
)
from backend.db.constants import (
    AiStepSource,
    AutomationBlockKind,
    AutomationBlockSubtype,
    AutomationRunStatus,
    AutomationStatus,
    AutomationTrigger,
    EnvironmentSessionEndReason,
    MaxAutonomy,
    PathWhen,
    StepRole,
    UserRole,
)
from backend.environments.context import RunFile, RunOutputFiles, run_files, run_output_files
from backend.environments.service_dispatch import ServiceCredentialRejectedError
from backend.oauth.consent import OAuthConsentRequired
from backend.providers.refusal import (
    ModelRefusal,
    RefusalCategory,
    classify_model_refusal,
    log_model_refusal,
)
from backend.rbac.enforce import check_persona_skill_dispatchable
from backend.services import environment_sessions
from backend.services._automations_engine import (
    automation_has_broken_step,
    close_automation_run,
    get_instance_status_and_error,
    get_user_by_id,
    insert_automation_run_delivery,
    load_automation_edges,
    load_automation_paths,
    load_instance_steps_by_step_id,
    load_run_graph_steps,
    open_automation_run,
    own_automation_persona,
    owner_reaches_blueprint,
    run_persona_for_blueprint,
    skill_labels_and_enabled,
)
from backend.services._automations_persona_steps import is_ai_step
from backend.services._automations_run_state import (
    consume_run_state,
    graph_fingerprint,
    link_rerun_run,
    store_failed_run_state,
)
from backend.services._conversations_persistence import create_conversation
from backend.services._own_automation_steps import approved_tools_for_instance_step
from backend.services.automation_names import effective_name
from backend.services.automation_writes import automations_allow_writes
from backend.services.effective_access import effective_flags
from backend.services.mcp_credentials import CredentialRefused, CredentialRequired

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.automations import (
        Automation,
        AutomationBlock,
        AutomationEdge,
        AutomationInstance,
        AutomationInstanceStep,
        AutomationPath,
        AutomationStep,
    )
    from backend.db.models.conversations import Conversation

logger = logging.getLogger(__name__)


# --- App-layer operator allowlist (never eval/exec) -------------------------

# Closed set consumed by ``_evaluate_predicate``. Matches the operator
# vocabulary declared in the seeded ``condition/expression`` block's
# ``parameter_schema`` (backend/db/seed.py) — kept in sync deliberately (this
# is app code, not a DB CHECK).
CONDITION_OPERATORS: frozenset[str] = frozenset(
    {"gt", "lt", "gte", "lte", "eq", "ne", "contains", "matches", "is_empty", "non_empty"}
)

# Condition branch keys come from ``automation_paths`` (the authoritative
# outcome rows), NOT from ``params["outcomes"]``, which
# is composer-UI shape only (see backend/db/seed.py). See
# ``_select_outcome_key`` — the true/false branch mapping is pinned by each
# path's ``when`` column (migration 0080).


class ConditionEvaluationError(Exception):
    """A condition step's operator/operands could not be evaluated (unknown
    operator, or a numeric operator applied to non-numeric operands, or an
    invalid regex for ``matches``). Never raised for an allowlisted operator
    with well-formed operands. Caught by ``run_graph``'s generic error
    handling and mapped to ``status='error'`` with a sanitized message."""


class AutomationGraphMalformedError(Exception):
    """The stored graph is structurally unusable — e.g. an edge references a
    step that is not part of this automation, or a step's
    ``container_step_id`` chain cycles back on itself, directly
    (self-containment) or via one or more intermediate containers (mutual
    containment, fix 5; see
    ``_detect_containment_cycle``). Fail-closed: the run aborts with a
    sanitized error rather than executing a partial graph."""


class AutomationGraphUnsupportedError(Exception):
    """Raised when ``run_graph`` is asked to execute a graph it cannot yet
    run. Top-level ``for_each`` loops execute for real
    (see ``_run_for_each_loop``) — the ONE remaining case this guards is a
    **nested** ``for_each`` (a loop reachable inside another loop's body):
    rejected because ``{each.*}`` can't disambiguate inner from
    outer under nesting, and caps would multiply. Caught by ``run_graph``'s
    error matrix and mapped to a clean, friendly run failure — never a raw
    traceback."""


class BlueprintNotOfferedError(RBACDeniedError):
    """The owner of an instance of an ADMIN blueprint no longer reaches it
    through any persona they are connected to (the persona
    link governs automations the way ``persona_skills`` governs skills).

    A subclass of ``RBACDeniedError`` so ``run_graph``'s existing denial
    branch handles it exactly like a pinned skill the owner lost: the run
    closes ``rbac_denied``, the instance goes to ``status='error'`` with a
    ``last_error`` naming the rule, and the owner resumes it once they are
    connected again. Raised before any step runs, so it costs nothing."""


async def _resolve_run_persona(
    db: AsyncSession, blueprint_id: UUID, owner_id: UUID, pinned_skill_ids: list[UUID]
) -> UUID:
    """The persona a run of an admin blueprint runs under (every
    admin blueprint): the first
    persona, in the owner's
    picker order, through which they reach the blueprint
    (``persona_automations`` ∩ connected, usable) — and the pair check: it
    must offer every pinned skill of the blueprint's ``library_skill``
    steps (``check_persona_skill_dispatchable``). Refuses BEFORE any step
    runs, so a mismatch costs nothing: ``BlueprintNotOfferedError`` when no
    persona reaches the blueprint, ``PersonaDoesNotOfferSkillError`` (reason
    ``persona_does_not_offer_skill``) when the run persona does not offer a
    step's enabled skill — both land in ``run_graph``'s RBAC branch
    (``status='error'``, like a lost pinned skill). A DISABLED skill is
    left to the step's own gate, which names it as disabled
    (``SkillUnavailableError``)."""
    found = await run_persona_for_blueprint(db, blueprint_id, owner_id)
    if found is None:
        raise BlueprintNotOfferedError(
            f"None of user {owner_id}'s connected personas offers blueprint {blueprint_id}"
        )
    persona_id, persona_name = found
    await _check_pinned_skills(
        db,
        persona_id=persona_id,
        persona_name=persona_name,
        owner_id=owner_id,
        pinned_skill_ids=pinned_skill_ids,
        what=f"blueprint {blueprint_id}",
    )
    return persona_id


async def _check_pinned_skills(
    db: AsyncSession,
    *,
    persona_id: UUID,
    persona_name: str,
    owner_id: UUID,
    pinned_skill_ids: list[UUID],
    what: str,
) -> None:
    """The pair check of ``_resolve_run_persona``/``_resolve_own_run_persona``:
    *persona_id* must offer every pinned skill (a personal skill: its home
    persona, to its owner) — ``PersonaDoesNotOfferSkillError`` before any step
    runs. A DISABLED skill is left to the step's own gate."""
    labels = await skill_labels_and_enabled(db, pinned_skill_ids)
    for skill_id in pinned_skill_ids:
        if await check_persona_skill_dispatchable(owner_id, persona_id, skill_id, db):
            continue
        display_name, enabled = labels.get(skill_id, (None, True))
        if not enabled:
            continue
        raise PersonaDoesNotOfferSkillError(
            f"{PersonaDoesNotOfferSkillError.reason}: run persona {persona_name!r} of "
            f"{what} (user {owner_id}) does not offer pinned skill {skill_id}",
            persona_display_name=persona_name,
            skill_display_name=display_name,
            persona_name=persona_name,
        )


async def _resolve_own_run_persona(
    db: AsyncSession,
    *,
    automation_id: UUID,
    owner_id: UUID,
    persona_id: UUID,
    pinned_skill_ids: list[UUID],
) -> UUID:
    """The persona a run of an employee's OWN automation runs under:
    its own ``automations.persona_id`` — every AI step runs as it.
    Refuses BEFORE any step: ``AutomationPersonaUnreachableError`` when the
    owner is disconnected from it or it is disabled (the automation is
    dormant; the owner's message names the persona only),
    ``AutomationBrokenStepError`` for a step whose personal skill was deleted,
    ``PersonaDoesNotOfferSkillError`` when the persona no
    longer offers a step's skill. All land in ``run_graph``'s
    RBAC branch (``status='error'``; the owner resumes once fixed)."""
    reach = await own_automation_persona(db, persona_id, owner_id)
    if reach is None or not reach[1]:
        raise AutomationPersonaUnreachableError(
            f"User {owner_id} cannot reach persona {persona_id} of own automation "
            f"{automation_id} (disconnected, disabled or gone)",
            persona_display_name=reach[0] if reach is not None else "its persona",
        )
    if await automation_has_broken_step(db, automation_id):
        raise AutomationBrokenStepError(
            f"Own automation {automation_id} has a personal-skill step whose skill was deleted"
        )
    await _check_pinned_skills(
        db,
        persona_id=persona_id,
        persona_name=reach[0],
        owner_id=owner_id,
        pinned_skill_ids=pinned_skill_ids,
        what=f"own automation {automation_id}",
    )
    return persona_id


class AutomationLoopListRefError(Exception):
    """A ``for_each`` step's ``list_ref`` did not resolve to an actual
    ``list`` — an unsubstituted literal token,
    ``None``, a dict, or (deliberately never coerced: Python iterates a
    string one character at a time, which would fire up to ``hard_ceiling``
    nonsense LLM calls on an unattended run) a string.

    Carries only the resolved value's TYPE NAME, never the value itself —
    it may be large or sensitive (e.g. a webhook payload) — matching this
    module's sanitized-``last_error`` discipline. An EMPTY list is NOT this
    case (legitimate, zero iterations, ``[]``, success).
    """

    def __init__(self, step_id: UUID, resolved_type: str) -> None:
        self.step_id = step_id
        self.resolved_type = resolved_type
        super().__init__(
            f"for_each step {step_id}: list_ref resolved to a {resolved_type!r}, not a list"
        )


def _credential_refused_owner_message(
    automation_name: str, exc: CredentialRefused | ServiceCredentialRejectedError
) -> str:
    """The owner's message when a service's target system refused their credential
    the service by name and the way out - never the target's own text."""
    service = (
        exc.server_display_name
        if isinstance(exc, CredentialRefused)
        else exc.service_name or "service"
    )
    return (
        f'⚠️ Automation "{automation_name}" could not complete because the "{service}" '
        "service refused your credential. Replace it under Connected Integrations, "
        "then resume the automation."
    )


def _refusal_owner_message(refusal: ModelRefusal) -> str:
    """What the owner reads for a run a provider refusal ended —
    never the provider's own text."""
    if refusal.category is RefusalCategory.TOO_LONG:
        return AUTOMATION_CONTEXT_TOO_LONG_MESSAGE
    return AUTOMATION_MODEL_REFUSED_MESSAGE


class AutomationLoopAllIterationsFailedError(Exception):
    """Every iteration of a ``for_each`` loop failed.
    A single failing iteration is NOT fatal — it contributes an
    error entry to the loop's result list and the run continues (iterations are
    independent, a carve-out from the error matrix) — but a WHOLLY
    broken loop must not silently deliver an empty result and report
    success. An empty ``list_ref`` (zero iterations) is NOT this case — see
    ``AutomationLoopListRefError``'s docstring."""

    def __init__(self, step_id: UUID, attempted: int, causes: Sequence[BaseException] = ()) -> None:
        self.step_id = step_id
        self.attempted = attempted
        # Each failed iteration's exception, so a loop wholly
        # broken by one model refusal is reported as that refusal.
        self.causes = tuple(causes)
        super().__init__(f"for_each step {step_id}: all {attempted} iteration(s) failed")


def _loop_refusal(exc: AutomationLoopAllIterationsFailedError) -> ModelRefusal | None:
    """The refusal a wholly failed loop died of: every iteration's cause is a
    provider refusal of the same category (the first one is returned), else
    ``None``."""
    refusals = [classify_model_refusal(c) for c in exc.causes]
    if not refusals or any(r is None for r in refusals):
        return None
    first = refusals[0]
    assert first is not None
    return first if all(r is not None and r.category is first.category for r in refusals) else None


def _to_number(text: str) -> float | None:
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _evaluate_predicate(operator: str, left: str, right: str) -> bool:
    """Evaluate one allowlisted predicate over two ALREADY-RESOLVED strings.

    Never ``eval``/``exec`` — every operator is a fixed, reviewed branch.
    Raises ``ConditionEvaluationError`` for an operator outside
    ``CONDITION_OPERATORS`` or operands an operator can't make sense of.
    """
    if operator not in CONDITION_OPERATORS:
        raise ConditionEvaluationError(f"unknown condition operator {operator!r}")

    if operator == "is_empty":
        return left == ""
    if operator == "non_empty":
        return left != ""
    if operator == "contains":
        return right in left
    if operator == "matches":
        # RE2, not `re` — the pattern is USER-SUPPLIED and evaluated inside an
        # unattended background run on the app's own event loop, so a
        # catastrophic-backtracking pattern would stall every HTTP request and
        # chat WebSocket in the process, not just this automation (measured
        # with `re`: `(a+)+$` against 31 chars ≈ 132s, scaling ~×4 per added
        # character). RE2 is linear-time by construction — it has no
        # backtracking, so no pattern can blow up on it. The trade is that RE2
        # rejects backreferences/lookaround; such a pattern raises here and is
        # surfaced as a normal invalid-regex condition error.
        try:
            return re2.search(right, left) is not None
        except re2.error as exc:
            raise ConditionEvaluationError(f"invalid regex for 'matches': {exc}") from exc

    if operator in ("gt", "lt", "gte", "lte"):
        lf, rf = _to_number(left), _to_number(right)
        if lf is None or rf is None:
            raise ConditionEvaluationError(
                f"operator {operator!r} requires numeric operands, got {left!r} / {right!r}"
            )
        if operator == "gt":
            return lf > rf
        if operator == "lt":
            return lf < rf
        if operator == "gte":
            return lf >= rf
        return lf <= rf  # lte

    # eq / ne — numeric-aware (so "10" == "10.0" reads as equal), falls back
    # to a plain string comparison when either side isn't numeric.
    lf, rf = _to_number(left), _to_number(right)
    equal = (lf == rf) if (lf is not None and rf is not None) else (left == right)
    return equal if operator == "eq" else not equal


def _select_outcome_key(
    step: AutomationStep, is_true: bool, paths_by_step: dict[str, list[AutomationPath]]
) -> str | None:
    """Map a condition's boolean result to the outcome_key of one of its paths.

    ``automation_paths`` is the AUTHORITATIVE source of a condition's outcomes
    (a path is a real row, and ``automation_edges``'
    composite FK references it). ``params["outcomes"]`` is composer-UI shape
    only and is NOT read here: sourcing branch keys from it silently pruned the
    entire graph whenever the real path rows used any other keys, and the run
    still reported success.

    The true/false branch mapping is pinned by each path's ``when`` column
    (``'true'`` | ``'false'`` — ``PathWhen``, migration
    0080), NOT authoring order. This retires a positional convention
    (``paths[0]``=true / ``paths[1]``=false, ordered by ``created_at``/``id``)
    that silently inverted a condition whenever the composer's path-lifecycle
    UI deleted and recreated an outcome — no UI reordering needed.

    Nothing in the schema requires a condition to have two paths — a
    "notify me only when X" shape (``trigger -> condition -> (yes: delivery)``,
    no ``when='false'`` branch at all) is legitimate and common. So:

    - ``is_true`` and no ``when='true'`` path: genuinely unroutable — raises
      ``ConditionEvaluationError``.
    - ``is_true`` and a ``when='true'`` path exists: return its outcome_key.
    - not ``is_true`` and no ``when='false'`` path: there is no false branch
      to take. Returns ``None`` rather than inventing a magic string that
      could collide with a real ``outcome_key`` — the caller's edge-matching
      treats "no outcome selected" as "no active branch edges", so the false
      side simply prunes with nothing downstream running.
    - not ``is_true`` and a ``when='false'`` path exists: return its
      outcome_key.
    """
    paths = paths_by_step.get(str(step.id)) or []
    target_when = PathWhen.TRUE if is_true else PathWhen.FALSE
    for path in paths:
        if path.when == target_when:
            return path.outcome_key
    if is_true:
        raise ConditionEvaluationError(
            f"condition step {step.id} evaluated true but has no "
            "when='true' outcome path row — check its automation_paths rows"
        )
    return None


def _evaluate_condition(
    ctx: GraphRunContext,
    step: AutomationStep,
    namespace: dict[str, Any],
    paths_by_step: dict[str, list[AutomationPath]],
) -> tuple[dict[str, Any], str | None]:
    """Evaluate a ``condition/expression`` step against the current namespace.

    Returns ``(result, outcome_key)`` — ``result`` is captured into the
    namespace under the step's ``output_key`` (if set), ``outcome_key`` is
    the winning branch's key used to select which outgoing edges to follow.
    ``outcome_key`` is ``None`` when the predicate evaluated false and the
    condition has no false-branch path row (see ``_select_outcome_key``) —
    every outgoing edge simply fails to match and that side prunes.
    """
    params = _step_effective_params(ctx, step)
    left_raw = params.get("left_ref") or ""
    right_raw = params.get("right") or ""
    operator = params.get("operator") or ""

    left_value = variables.resolve(left_raw, namespace)
    right_value = variables.resolve(right_raw, namespace)

    is_true = _evaluate_predicate(operator, left_value, right_value)
    outcome_key = _select_outcome_key(step, is_true, paths_by_step)

    result = {
        "left": left_value,
        "right": right_value,
        "operator": operator,
        "outcome": outcome_key,
    }
    return result, outcome_key


def _stringify(value: Any) -> str:
    """Render a resolved value as delivery content.

    Mirrors ``variables.resolve``'s own documented stringification
    convention (a dict/list leaf is rendered via ``str()``) — formatting a
    fan-in dict into pretty prose is explicitly NOT the engine's job (the
    delivery ``shape`` config owns that later); this is the plain fallback.
    """
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return str(value)


def _shape_fan_in(pairs: list[tuple[AutomationStep, Any]]) -> Any:
    """The fan-in shaping — factored out so the
    ``for_each`` loop output can reuse it VERBATIM for each
    iteration's result, not reimplement it: zero predecessors -> ``None``
    (no active upstream — mirrors the delivery-step ``_NO_RESULT`` guard's
    ``upstream is None`` convention); exactly one -> that predecessor's raw
    result (unwrapped, not a single-key dict — keeps a backfilled
    single-path graph behaviourally identical to the old linear runner);
    two-plus -> a dict keyed by each predecessor's ``output_key`` (falling
    back to its id — the same "no output_key set" fallback used
    for a single predecessor)."""
    if not pairs:
        return None
    if len(pairs) == 1:
        return pairs[0][1]
    shaped: dict[str, Any] = {}
    for pred_step, pred_result in pairs:
        key = pred_step.output_key or str(pred_step.id)
        shaped[key] = pred_result
    return shaped


def _is_no_result(value: Any) -> bool:
    """True when *value* carries nothing worth delivering to the owner —
    the generalised form of the delivery-step guard.
    Reproduced through the REAL default executor as two concrete
    shapes, both covered here:

    - A legitimately EMPTY for_each (zero items, ``[]``,
      success) delivered directly — stringifying it produces the
      meaningless literal ``"[]"``.
    - A loop whose body is pruned on EVERY iteration (e.g. a condition that
      never takes its "yes" edge) — each iteration's fan-in is ``pairs=[]``
      -> ``_shape_fan_in`` -> ``None`` (the "one entry per
      iteration" still holds; a pruned iteration just has nothing IN its
      entry — it is NOT the all-failed guard, since nothing threw)
      — so the loop's own result is ``[None, None, ...]``, and
      stringifying THAT produces junk like ``"[None, None, None]"``.

    Recursive by construction: ``None`` is no-result; a list is no-result
    iff EVERY entry is (vacuously true for ``[]``, covering both shapes
    above with one rule); anything else (a real value, or a per-item
    ``{"error": ...}`` entry) is delivery-worthy and is
    NOT no-result — a list with even ONE such entry is not filtered out.
    """
    if value is None:
        return True
    if isinstance(value, list):
        return all(_is_no_result(v) for v in value)
    return False


def try_coerce_positive_int(value: Any) -> int | None:
    """Pure coercion — no logging, no notion of "absent vs. present-but-bad"
    (see ``_coerce_positive_int`` below, the logging wrapper this module's
    own ``for_each`` execution path uses, for that). Returns ``None`` for
    anything that isn't a genuine positive integer:
    ``None`` itself, ``bool`` (a ``CHECK``-adjacent gotcha — ``bool`` is a
    subclass of ``int`` in Python), zero/negative numbers, a non-integral
    ``float`` (``7.9`` — silently flooring/rounding a value the user typed
    is its own kind of silent override, so this is rejected, not coerced),
    non-numeric strings, or any other type. A CLEAN integral ``float``
    (``7.0``) IS accepted (``-> 7``) — JSON has no separate int type, so a
    ``for_each`` request body's ``item_cap`` plausibly arrives that way for
    a value the user typed as ``7``. ``float.is_integer()`` is used (not
    ``value == int(value)``) so ``nan``/``inf`` fail cleanly instead of
    raising inside ``int()``.

    Public (no leading underscore) — reused outside this module by
    ``backend.api.automations``' ``AutomationBlockOut`` projection
    for ``default_item_cap``/``hard_ceiling``, which wants the
    exact same "malformed admin config reads as absent, never raises"
    tolerance the engine applies at execution time, without this read path
    caring about the automation/step-scoped WARN logging ``_coerce_positive_int``
    layers on top for the execution path."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        if not value.is_integer():
            return None
        parsed = int(value)
        return parsed if parsed > 0 else None
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
        except (ValueError, AttributeError):
            return None
        return parsed if parsed > 0 else None
    return None


def _coerce_positive_int(
    value: Any,
    *,
    label: str,
    automation_id: UUID | None = None,
    step_id: UUID | None = None,
) -> int | None:
    """Best-effort coercion to a positive ``int`` for cap-ish config/param
    values — NEVER raises. Malformed admin
    block config (``config.default_item_cap``/``caps.hard_ceiling``) or
    absent/malformed user ``item_cap`` input must fall back to a sane
    default rather than crash a run — see ``DEFAULT_AUTOMATION_LOOP_*`` in
    ``backend/constants.py``.

    An ABSENT value (``None`` — the normal "caller didn't set this") never
    warns. A value that IS SUPPLIED but can't be used as a positive whole
    number (``0``, ``-5``, ``"abc"``, a non-integral float, a ``bool``, …)
    WARNS, naming *label* and the rejected value, before falling back
    — because the caller's own fallback
    default (e.g. a block's ``default_item_cap``) may be HIGHER than what
    was actually asked for, silently honouring a present-but-bad
    ``item_cap`` is a silent OVERRIDE of an evident (if malformed) user
    intent, not merely "the caller expressed no opinion"."""
    if value is None:
        return None
    coerced = try_coerce_positive_int(value)
    if coerced is None:
        logger.warning(
            "Automation %s for_each step %s: %s %r is not a usable positive "
            "whole number — falling back to the default instead of the "
            "supplied value",
            automation_id,
            step_id,
            label,
            value,
        )
    return coerced


def effective_step_params(
    blueprint_params: dict[str, Any] | None, instance_params: dict[str, Any] | None
) -> dict[str, Any]:
    """The overlay rule: a step's
    EFFECTIVE params at run/schedule time are the blueprint step's own
    ``automation_steps.params`` (the block's DEFAULTS — see that
    model's docstring) overlaid, KEY BY KEY, by the owner's
    ``automation_instance_steps.params`` for the matching (instance, step)
    row — the instance's value for a given key wins whenever it sets that
    key at all; a key the instance never set falls back to the blueprint's
    default.

    This is a SHALLOW, top-level merge — ``{**blueprint, **instance}`` —
    not a deep/recursive merge of nested dict values. A key present in both
    with different nested shapes takes the INSTANCE's value WHOLESALE, no
    per-nested-key merging. Every ``automation_steps.params`` /
    ``automation_instance_steps.params`` payload in this codebase is a flat
    ``{name: value}`` map (block ``parameter_schema`` fields), so a deeper
    merge has never been needed and would just be unused generality.

    For every private blueprint reachable today (the only kind that
    exists — there is no admin blueprint-authoring surface), the blueprint
    step's params and its sole instance-step's params are written IN SYNC
    by every mutating call site (``create_automation``, ``update_automation``,
    ``save_automation_graph`` — see each one's docstring), so this overlay
    is a no-op in practice: it returns the same dict either source would
    have on its own. The mechanism is exercised for real the moment a
    shared blueprint with divergent per-user params exists (a later slice) —
    tests pin the overlay directly, by writing an instance-step's params
    to a DIFFERENT value than its blueprint step's and asserting the
    instance's value is what a run actually sees.

    ``None`` for either input is treated as ``{}`` (mirrors every existing
    ``step.params or {}`` read site this function replaces).
    """
    return {**(blueprint_params or {}), **(instance_params or {})}


TRIGGER_SCHEDULE_KEYS = ("interval_seconds", "cron", "timezone", "jitter_seconds")
"""The keys that together make up a ``trigger/scheduled`` step's schedule:
``interval_seconds`` and ``cron`` are mutually-exclusive alternatives (never
both meant to apply at once — ``_compute_next_run_at`` gives
``interval_seconds`` precedence whenever both are present) and ``timezone``
travels with ``cron`` (decision 2026-11-17; ``daily_at`` was
retired into ``cron``), as does ``jitter_seconds``, the spread of a cron
schedule (refused with ``interval_seconds``). A write that sets
``interval_seconds`` or ``cron``
OWNS the whole schedule: the other keys are explicitly nulled (a ``timezone``
alone is not a schedule choice — it overlays the blueprint's own cron).
Shared by
every write site that overlays a TRIGGER step's SCHEDULE onto an instance row
(``normalize_trigger_schedule_override`` below) and the one read site that
heals a legacy overlay missing the exclusivity (``effective_trigger_params``
below) — see each one's own docstring."""


def _owns_schedule(params: dict[str, Any]) -> bool:
    """True when *params* sets ``interval_seconds`` or ``cron`` (even to None):
    it then owns the whole schedule — see ``TRIGGER_SCHEDULE_KEYS``."""
    return "interval_seconds" in params or "cron" in params


def normalize_trigger_schedule_override(override: dict[str, Any]) -> dict[str, Any]:
    """The single source of truth for the TRIGGER-schedule mutual-exclusivity
    WRITE rule. Every site that writes a TRIGGER step's
    instance-overlay params (``enable_blueprint``'s per-step merge,
    ``update_instance``'s ``params`` and ``schedule`` branches,
    ``backend/services/automation_blueprints.py``) must route *override*
    (the caller-supplied dict for THIS write — not the blueprint's own
    default) through this function before storing it, rather than hand-
    rolling the rule at each site: a site that hand-implemented its OWN,
    unconditional copy regressed an EMPTY override (``{}``) into permanently nulling a still-
    enabled instance's cursor — three sites hand-implementing one rule
    drifted out of sync.

    - If *override* sets EITHER ``interval_seconds`` or ``cron`` at all,
      return it with every OTHER schedule key (``interval_seconds``,
      ``cron``, ``timezone``) explicitly nulled — a ``None`` value is
      still a key the override SET, so it overlays (and clears) the
      blueprint's own value for that key exactly like a real value would;
      ``_compute_next_run_at`` already treats a ``None`` schedule key
      identically to an absent one. This is what stops the blueprint's
      UNCHOSEN schedule key from silently winning on a later overlay read,
      and makes ``timezone`` travel with ``cron`` (a cron override with no
      timezone is read in UTC, not in the blueprint's zone).
    - If *override* sets NEITHER ``interval_seconds`` nor ``cron`` (including the empty dict —
      "I have no override for this step"), return it UNCHANGED. This is
      NOT "clear the schedule" — it must fall through to the blueprint's
      own schedule on the next read, which is exactly what
      ``effective_trigger_params`` below does for an overlay dict that
      carries neither key. Returning a two-key null-filled dict here
      instead would make an empty PATCH permanently
      clear a live automation's cursor.

    A plain, allocation-only function — no ``StepRole`` check, no session,
    no side effects; callers apply it only for a TRIGGER step (a
    ``trigger/webhook`` step's override never sets either key, so this is a
    no-op there too).
    """
    if _owns_schedule(override):
        return {key: None for key in TRIGGER_SCHEDULE_KEYS} | override
    return dict(override)


def effective_trigger_params(
    blueprint_params: dict[str, Any] | None, instance_params: dict[str, Any] | None
) -> dict[str, Any]:
    """``effective_step_params`` for a TRIGGER step's schedule, HEALING a
    pre-existing single-key instance overlay row — one written before every
    write site normalized to ``normalize_trigger_schedule_override``'s full,
    explicitly-null-filled two-key shape — on
    READ.

    ``effective_step_params`` itself is a generic, domain-unaware SHALLOW
    merge (``{**blueprint, **instance}``) used for every block's params,
    not just a trigger's schedule — a key the instance dict never mentions
    falls through to the blueprint's own value. That is exactly right for
    an ordinary param, but wrong for the two SCHEDULE keys, which are
    mutually exclusive alternatives: an instance row that sets ONLY ONE of
    them (every row a caller of ``normalize_trigger_schedule_override``
    writes today does, when it writes one at all — but an OLDER row, from
    before every write site was normalized, would not) must be read as the
    instance choosing to own the WHOLE schedule, not as "the other key was
    never touched, fall back to the blueprint's". Without this healing, a
    legacy single-key row would silently let the blueprint's competing
    schedule key win on every cursor recompute — the exact bug the write sites were fixed for,
    reappearing on READ instead of at a write site this function doesn't
    control (a row already in the wild, or one from before a caller
    existed at all).

    Concretely: if *instance_params* sets ``interval_seconds`` or ``cron`` at
    all, every schedule key (``timezone`` included) is nulled
    to the blueprint's exclusion before overlaying —
    a no-op for a row already in the two-key shape, since nulling a key
    the instance already set to a real value does nothing (the instance's
    own value still wins in the shallow merge below). Not applied when
    *instance_params* sets NEITHER schedule key — that is a genuine "this
    step's schedule was never overridden" case (including the empty dict
    ``normalize_trigger_schedule_override`` now deliberately returns
    unchanged for that case), and must still fall through to
    the blueprint's own default.

    Deliberately its OWN function, not a change to ``effective_step_params``
    — that function stays generic and domain-unaware; the schedule-specific
    exclusivity rule lives only in this pair of functions (write/read), used
    by every caller in this codebase that overlays or recomputes a TRIGGER
    step's cursor: ``backend/services/automation_blueprints.py``'s
    ``update_instance``/``resume_instance`` and ``backend/automations/
    scheduler.py``'s own post-run recompute
    (which used the bare ``effective_step_params`` for this exact recompute
    until it was routed through this read function too)."""
    instance_params = dict(instance_params or {})
    if _owns_schedule(instance_params):
        for key in TRIGGER_SCHEDULE_KEYS:
            instance_params.setdefault(key, None)
    return effective_step_params(blueprint_params, instance_params)


def _step_effective_params(ctx: GraphRunContext, step: AutomationStep) -> dict[str, Any]:
    """``effective_step_params`` for one step, reading the instance-step
    overlay off ``ctx.instance_steps`` (built once per run — see
    ``run_graph``). A step absent from ``ctx.instance_steps`` (should not
    happen for any step reachable from a fired trigger — the write paths
    keep an instance-step row for every blueprint step, see
    ``services/automations.py``/``services/automation_graph.py``) falls back
    to the blueprint's own params unchanged, exactly as ``step.params or {}``
    always did before this overlay existed."""
    inst_step = ctx.instance_steps.get(step.id)
    return effective_step_params(step.params, inst_step.params if inst_step is not None else None)


def _step_effective_trigger_params(ctx: GraphRunContext, step: AutomationStep) -> dict[str, Any]:
    """``_step_effective_params``'s sibling for a TRIGGER step
    — routes through
    the HEALING ``effective_trigger_params`` instead of the generic
    ``effective_step_params``, exactly like every other TRIGGER-step read
    in this codebase (``automation_out``, and every private/shared-blueprint
    cursor recompute). Both of this module's own TRIGGER-step reads use
    this: the fired root trigger's ``namespace["trigger"]`` (``run_graph``)
    and the defensive "second trigger reachable in this subgraph" branch
    below. Without this, a legacy single-key instance overlay row renders
    correctly via ``GET``/``automation_out`` (the daily cursor, the healed
    params) while the SAME row's engine-side ``namespace["trigger"]`` still
    showed the blueprint's competing schedule key leaking through the bare
    merge — the API and the engine disagreeing about one row's own
    params."""
    inst_step = ctx.instance_steps.get(step.id)
    return effective_trigger_params(
        step.params, inst_step.params if inst_step is not None else None
    )


def _resolve_params(value: Any, namespace: dict[str, Any]) -> Any:
    """Recursively resolve every string leaf of a step's ``params`` against
    the run namespace via ``variables.resolve``."""
    if isinstance(value, str):
        return variables.resolve(value, namespace)
    if isinstance(value, dict):
        return {k: _resolve_params(v, namespace) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_params(v, namespace) for v in value]
    return value


def _find_unsubstituted_placeholders(template: str, params: dict[str, Any]) -> list[str]:
    """Return the field names in *template* that ``_render_prompt``
    (``runner.py``'s ``str.format_map`` + ``_SafeDict``) would leave
    UN-substituted given *params* — i.e. exactly the keys
    ``_SafeDict.__missing__`` gets invoked for, and that therefore render
    LITERALLY (as ``{key}``) into the final LLM prompt instead of a value.

    Deliberately parses *template* with ``string.Formatter().parse`` rather
    than regex-scanning the RENDERED output: a legitimate template may
    escape literal braces as ``{{like this}}``, which ``str.format_map``
    itself renders as a literal single-brace ``{like this}`` — indistinguishable
    from a real unsubstituted placeholder if you only look at the output.
    ``Formatter().parse`` resolves that ambiguity structurally, at PARSE
    time: escaped ``{{``/``}}`` pairs are folded into literal text and never
    yield a field entry at all, so they can never be mistaken for a
    substitution candidate here — only genuine single-brace fields (the
    exact shape ``_render_prompt`` substitutes) are considered.
    """
    missing: list[str] = []
    for _literal_text, field_name, _format_spec, _conversion in string.Formatter().parse(template):
        if not field_name:
            continue
        # `_SafeDict` is a plain dict-style mapping — `_render_prompt` never
        # uses attribute/index access ("{key.attr}"/"{key[0]}") in practice,
        # but take the leading identifier defensively so a field with one
        # doesn't collide with an existing top-level key under a false name.
        base = field_name.split(".", 1)[0].split("[", 1)[0]
        if base and base not in params and base not in missing:
            missing.append(base)
    return missing


# --- Step executor contract ---------------------------------------------------


@dataclass
class GraphRunContext:
    """Everything a ``step_executor`` needs to dispatch one step — threaded
    through ``run_graph`` so the executor signature itself stays small.
    Constructed once per run by ``run_graph``. Every field is read-only from
    the executor's point of view.

    Used to carry ``external_trigger_keys``/``current_namespace`` in earlier
    revisions of this module, to feed a provenance-based Chat Policy
    screening namespace. That mechanism —
    and every earlier one before it — is deleted (fifth
    rebuild; see ``ai_step_dispatch.py``'s module docstring's "Chat Policy"
    section): the guard now screens the ai_step's fully rendered prompt
    directly, so there is no screening namespace left to build and nothing
    here needs to feed one.

    Additions: ``instance``/``instance_steps`` are
    what the runner primitives (``_get_or_create_conversation``,
    ``_resolve_delivery_conversation``, ``_deliver_webhook``, all reused from
    ``runner.py``) read/write — the blueprint's own ``automation``/
    ``AutomationStep`` runtime-state columns these replaced no longer even
    exist (migration 0094) — see this module's own
    docstring's "instance-driven" section. ``token_usage`` is
    the one MUTABLE field on this otherwise read-only context: a plain dict
    accumulator, mutated in place by ``_execute_ai_step`` after every ai_step
    dispatch (successful or not — whatever ``SupervisorResult.usage`` the
    call produced), so ``run_graph`` can close its ``automation_runs`` row
    with the run's TOTAL usage without a second, racy query against
    fire-and-forget-written ``audit_tool_calls`` rows.
    """

    db: AsyncSession
    automation: Automation
    owner_id: UUID
    user_role_name: str
    conversation: Conversation
    ceiling: str
    automation_run_id: UUID
    trigger: str
    instance: AutomationInstance
    instance_steps: dict[UUID, AutomationInstanceStep]
    token_usage: dict[str, int]
    # The persona every ai_step of an admin
    # blueprint's run runs under — set by ``run_graph`` before the first step
    # (``_resolve_run_persona``). For an employee's own automation it is the automation's own
    # ``persona_id`` (``_resolve_own_run_
    # persona``) — every AI step, personal-skill steps included, runs as it.
    # None only for a caller that bypasses that resolution (unit tests with
    # fake executors).
    run_persona_id: UUID | None = None
    # How many ai_steps of this run ended on the model's
    # output limit so far — a MUTABLE counter like ``token_usage``. A chat
    # delivery step adds its "cut off" note to the thread once it is above
    # zero; the run row counts the steps itself (``record_cut_off_step``).
    cut_off_steps: int = 0
    # What this run gathers for a possible Retry / Continue (its
    # input, finished steps' outputs, writes, the failed AI step's calls), and
    # — on a run started by Continue — the plan it replays: the finished
    # steps' outputs are not run again, the failed AI step resumes from its
    # stored calls.
    record: RunRecord = field(default_factory=RunRecord)
    plan: RerunPlan | None = None
    # The workspace switch "Allow automations to write", read once when the run
    # starts. False makes every AI step of an own automation read-only (``_step_ceiling``).
    writes_allowed: bool = True


# A step_executor is called ONLY for action(ai_step)/delivery steps —
# trigger/condition are pure engine logic (see the module docstring).
# ``upstream`` is either a single predecessor's raw result (exactly one
# active incoming edge — the backfilled-single-path case) or a
# dict[output_key, result] (a real fan-in).
StepExecutor = Callable[[GraphRunContext, "AutomationStep", dict[str, Any], Any], Awaitable[Any]]


def _run_usage_or_none(ctx: GraphRunContext) -> dict[str, int] | None:
    """``ctx.token_usage`` for closing this run's ``automation_runs`` row, or
    ``None`` when the run dispatched zero ai_steps (``requests == 0`` — see
    ``GraphRunContext``'s docstring) rather than a zero-valued dict that
    would misleadingly read as "an ai_step ran and used exactly 0 tokens"."""
    return ctx.token_usage if ctx.token_usage.get("requests") else None


def _step_ceiling(ctx: GraphRunContext, step: AutomationStep) -> str:
    """The autonomy ceiling one step runs under.

    An AI step (free prompt, shared skill or personal skill alike) of an employee's OWN
    automation, or of an instance of an ADMIN blueprint, runs ``UNRESTRICTED`` while the
    workspace allows automations to write: the per-call chokepoint then lets a write tool
    through only if its owner approved it for that step (``AutomationStepScope.approved``,
    keyed by the owner's own instance step, so one enabler's approval never reaches another's
    instance), still narrowed by RBAC, the security profile and the tool view. With the
    workspace switch off (``ctx.writes_allowed`` False) it keeps the read-only ceiling every
    admin block carries, personal-skill steps included: approvals are kept but do nothing.
    Every other step keeps the run's ceiling."""
    block = step.block
    if block is not None and is_ai_step(block):
        return MaxAutonomy.UNRESTRICTED if ctx.writes_allowed else MaxAutonomy.READ_ONLY
    return ctx.ceiling


@asynccontextmanager
async def _step_scope(ctx: GraphRunContext, step: AutomationStep) -> AsyncGenerator[None]:
    """The step an unattended run is executing, and the tools its owner
    approved for it, for the chokepoints' write gate and "ask before running" gate. Only a
    step that runs UNRESTRICTED (an AI step of the owner's own automation or of their
    instance of a blueprint, writes allowed) has one; every other step keeps the read-only
    ceiling, which needs none."""
    if _step_ceiling(ctx, step) != MaxAutonomy.UNRESTRICTED:
        yield
        return
    instance_step = ctx.instance_steps.get(step.id)
    approved = (
        await approved_tools_for_instance_step(ctx.db, instance_step.id)
        if instance_step is not None
        else frozenset()
    )
    token = automation_step_ctx.set(AutomationStepScope(step.id, approved))
    try:
        yield
    finally:
        automation_step_ctx.reset(token)


async def _default_step_executor(
    ctx: GraphRunContext,
    step: AutomationStep,
    resolved_params: dict[str, Any],
    upstream: Any,
) -> Any:
    """Real per-step dispatch — an ai_step calls the Supervisor (via the
    shared ``_execute_ai_step`` primitive); a delivery step sends the
    stringified upstream result via chat or outbound webhook (via the
    shared ``_deliver_message``/``_deliver_webhook``/
    ``_resolve_delivery_conversation`` primitives). Both are reused verbatim
    from ``runner.py`` — see the module docstring."""
    block: AutomationBlock | None = step.block
    if block is None:
        raise RuntimeError(f"automation step {step.id} has no block loaded")

    if block.kind == AutomationBlockKind.ACTION and block.subtype == AutomationBlockSubtype.AI_STEP:
        config = block.config or {}
        template = config.get("prompt_template", config.get("prompt", ""))
        if not template:
            # Loud, not a warn-and-skip: an ai_step
            # with no prompt has nothing to dispatch under EITHER Source mode
            # (free_prompt has nothing to draft from; library_skill has no
            # instruction for the model calling the pinned skill's tools) —
            # this is the exact "silent no-op" shape the project's own
            # discipline exists to prevent (see the RuntimeError below for
            # an unhandled kind/subtype, and ARCHITECTURE.md's Runner
            # paragraph). Reachable in practice on a pre-0084 ai_step block:
            # migration 0084 wipes config to {} for every pre-existing
            # ai_step row and leaves source/source_skill_id NULL — before
            # this fix, THAT state hit this guard and was silently skipped
            # (warn, no dispatch, no audit row, run reported success) before
            # ever reaching _execute_ai_step's own "no valid source" raise,
            # which the guard here made unreachable from a stale-config row.
            raise RuntimeError(
                f"automation {ctx.automation.id} ai_step block {block.id} has no "
                "prompt_template/prompt in config — cannot dispatch"
            )
        prompt = _render_prompt(template, resolved_params)
        unwired = _find_unsubstituted_placeholders(template, resolved_params)
        if unwired:
            # WARN, never a hard failure — a legitimate template can contain
            # literal braces (see _find_unsubstituted_placeholders), and this
            # is a config-quality signal, not a run failure. Without this the
            # placeholder rendered LITERALLY into the LLM prompt, the run
            # reported success, delivery fired, and nothing was logged —
            # the operator had no way to discover the automation needs
            # rewiring (e.g. via a {trigger.*} reference in the step's params).
            logger.warning(
                "Automation %s ai_step step %s: prompt_template has unwired "
                "placeholder(s) %s — rendered literally into the LLM prompt "
                "instead of a value. Wire them via the step's own params "
                "(e.g. a {trigger.*} reference to reach trigger data) so "
                "they resolve before dispatch.",
                ctx.automation.id,
                step.id,
                sorted(unwired),
            )
        # The Chat Policy guard (fifth rebuild —
        # see ai_step_dispatch.py's module docstring's "Chat Policy" section)
        # now screens `prompt` itself, inside the dispatch helper — no
        # params/namespace threading is needed here any more.
        source = block.source
        source_skill_id = block.source_skill_id
        if block.source == AiStepSource.PERSONAL_SKILL:
            # The skill is named by the STEP (the block is the
            # generic system one); it runs like a library skill, as the
            # automation's own persona. A step whose skill was deleted is a
            # run-start refusal (``_resolve_own_run_persona``) — this is its
            # backstop.
            if step.personal_skill_deleted or step.personal_skill_id is None:
                raise AutomationBrokenStepError(
                    f"automation {ctx.automation.id} step {step.id} has no personal skill"
                )
            source = AiStepSource.LIBRARY_SKILL
            source_skill_id = step.personal_skill_id
        step_cut_offs: list[CutOff] = []
        # On a Continue, the failed step resumes from the calls
        # it made (none dispatched again); every AI step hands back its own
        # record — the calls a failure left and the writes it dispatched.
        resume = (
            ctx.plan.resume if ctx.plan is not None and ctx.plan.resume_step_id == step.id else None
        )
        step_record = StepRecord()
        try:
            output = await _execute_ai_step(
                ctx.db,
                automation=ctx.automation,
                automation_instance_id=ctx.instance.id,
                owner_id=ctx.owner_id,
                user_role_name=ctx.user_role_name,
                conversation=ctx.conversation,
                ceiling=_step_ceiling(ctx, step),
                prompt=prompt,
                automation_run_id=ctx.automation_run_id,
                trigger=ctx.trigger,
                source=source,
                source_skill_id=source_skill_id,
                usage_accumulator=ctx.token_usage,
                run_persona_id=ctx.run_persona_id,
                cut_off_out=step_cut_offs,
                resume=resume,
                step_record=step_record,
            )
        except BaseException as exc:
            ctx.record.add_writes(step_record.writes)
            # A step inside a for_each body is never the one a Continue
            # resumes (its iteration is not replayable).
            if step.container_step_id is None:
                ctx.record.failed_step = FailedStep(step.id, exc, step_record)
            raise
        ctx.record.add_writes(step_record.writes)
        ctx.cut_off_steps += len(step_cut_offs)
        return output

    if block.kind == AutomationBlockKind.DELIVERY:
        # Parity with the linear runner's _NO_RESULT guard (runner.py): a
        # delivery reached with nothing upstream to deliver is SKIPPED with a
        # WARN, never sent. Without this, `_stringify(None) == ""` and the
        # owner receives an empty chat message.
        # `_is_no_result` generalises the
        # original `upstream is None` check to ALSO cover a for_each's
        # result list: a legitimately empty loop delivered
        # the literal string "[]", and a loop whose body is pruned on
        # every iteration delivered "[None, None, None]" — both are
        # exactly as "nothing to deliver" as a bare None, just shaped as a
        # list instead. See `_is_no_result`'s docstring for the full
        # reasoning (incl. why a list with even one real/error entry is NOT
        # this case).
        if _is_no_result(upstream):
            logger.warning(
                "Automation %s delivery step %s reached with no upstream result "
                "— skipping delivery",
                ctx.automation.id,
                step.id,
            )
            return None
        content = _stringify(upstream)
        if block.subtype == AutomationBlockSubtype.WEBHOOK:
            # Recorded before the call - a delivery that raised
            # may still have been sent, and Retry's warning must say so.
            ctx.record.add_writes([DELIVERY_WEBHOOK_WRITE_LABEL])
            await _deliver_webhook(
                ctx.db,
                ctx.automation,
                ctx.conversation,
                content,
                instance_id=ctx.instance.id,
                step_id=step.id,
                automation_run_id=ctx.automation_run_id,
            )
        else:
            instance_step = ctx.instance_steps.get(step.id)
            delivery_conversation = await _resolve_delivery_conversation(
                ctx.db, ctx.instance, ctx.automation, step, instance_step
            )
            # Captured BEFORE `_deliver_message` runs: that call dirties
            # `delivery_conversation` (bumps `message_count`) inside its own
            # savepoint, and a savepoint rollback (e.g. a `uq_messages_conv_seq`
            # collision absorbed as a retry) expires every column of a dirty
            # object, PK included — reading `.id` off the ORM object AFTER
            # the call can raise `MissingGreenlet` on a lazy re-fetch and
            # escape the "never crash the run" boundary.
            delivery_conversation_id = delivery_conversation.id
            # The files the run's steps delivered and this
            # delivery step has not attached yet go with the message.
            run_registry = run_output_files.get()
            pending_files = run_registry.pending_for(step.id) if run_registry else []
            ctx.record.add_writes([DELIVERY_CHAT_WRITE_LABEL])
            await _deliver_message(
                ctx.db,
                delivery_conversation,
                # The thread says so when a step of the run was
                # cut off; `content` itself (what flows on) is untouched.
                f"{content}\n\n{RUN_CUT_OFF_DELIVERY_NOTE}" if ctx.cut_off_steps else content,
                automation_run_id=ctx.automation_run_id,
                copy_files=[f.attachment_id for f in pending_files],
            )
            if run_registry is not None and pending_files:
                run_registry.mark_delivered(step.id, pending_files)
            # Record which conversation THIS run's
            # chat delivery posted to (per_run AND single modes alike; a
            # single-mode delivery still gets a new row per run even though
            # every run reuses the same conversation — see
            # AutomationRunDelivery's docstring on why UNIQUE(run_id,
            # step_id, conversation_id) doesn't collide here). Never called
            # for delivery/webhook above — no conversation to record.
            await insert_automation_run_delivery(
                ctx.db,
                run_id=ctx.automation_run_id,
                step_id=step.id,
                conversation_id=delivery_conversation_id,
            )
        return content

    raise RuntimeError(
        f"graph runner has no dispatch for block kind/subtype "
        f"({block.kind!r}, {block.subtype!r}) on step {step.id}"
    )


# --- Graph analysis -----------------------------------------------------------


def _reachable_from(root_id: str, adjacency: dict[str, list[AutomationEdge]]) -> set[str]:
    """BFS forward from ``root_id`` over ALL edges (ignoring outcome_key) —
    the STRUCTURAL descendant set, used to scope the topological sort. This
    is deliberately wider than "the steps that will actually run" (which
    depends on runtime branch selection) — everything structurally
    downstream of the root is discovered up front, not only the taken path.
    (For_each BODY members are never part of this set under well-formed
    data — see ``_run_reachable_subgraph``'s ``top_level`` filter
    filter.)"""
    reachable = {root_id}
    stack = [root_id]
    while stack:
        cur = stack.pop()
        for edge in adjacency.get(cur, ()):
            nxt = str(edge.to_step_id)
            if nxt not in reachable:
                reachable.add(nxt)
                stack.append(nxt)
    return reachable


def _topological_order(
    reachable: set[str],
    adjacency: dict[str, list[AutomationEdge]],
    incoming: dict[str, list[AutomationEdge]],
    steps_by_id: dict[str, AutomationStep],
) -> list[str]:
    """Kahn's algorithm over the reachable subgraph, deterministic tie-break
    by (``position``, ``id``) so test assertions on execution order are
    stable. The graph is acyclic by construction; a cycle
    surfaces here as a ``RuntimeError`` rather than an infinite loop."""
    in_degree = {sid: 0 for sid in reachable}
    for sid in reachable:
        for edge in incoming.get(sid, ()):
            if str(edge.from_step_id) in reachable:
                in_degree[sid] += 1

    def _sort_key(sid: str) -> tuple[int, str]:
        step = steps_by_id[sid]
        return (step.position or 0, sid)

    ready = sorted((sid for sid in reachable if in_degree[sid] == 0), key=_sort_key)
    order: list[str] = []
    while ready:
        ready.sort(key=_sort_key)
        cur = ready.pop(0)
        order.append(cur)
        for edge in adjacency.get(cur, ()):
            nxt = str(edge.to_step_id)
            if nxt not in reachable:
                continue
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)

    if len(order) != len(reachable):
        raise RuntimeError(
            "automation graph contains a cycle among its reachable steps — "
            "violates the DAG invariant"
        )
    return order


def _detect_containment_cycle(steps_by_id: dict[str, AutomationStep]) -> str | None:
    """Return the id of a step whose ``container_step_id`` chain cycles back
    on itself — self-containment (a step that is its own container) or a
    longer mutual cycle between two or more containers — or ``None`` when
    the containment forest is well-formed.

    A cycle silently ORPHANS every step in it under this module's
    container-driven dispatch model: ``_run_reachable_subgraph``'s
    ``top_level`` filter excludes anything with a non-null container, and
    nothing ever claims a cyclically-contained step as ITS body member
    either (each ``for_each``'s ``body_ids`` only matches
    ``container_step_id == <that loop's own id>``, which a cycle member
    never satisfies for any REAL loop) — so every step in the cycle is
    dispatched NOWHERE, ever, with no error at all. The structural check's
    "structural breakage must be visible" principle applies here too: fail
    loudly instead.

    Cycle-safe BY CONSTRUCTION — a per-start ``visited`` set, mirroring
    ``backend.automations.variables.available_roots``'s own
    container-chain walk — so this function terminates even when the data
    already contains a cycle; it never becomes the hang it exists to
    prevent. A dangling ``container_step_id`` (pointing at a step that
    doesn't exist at all) is a DIFFERENT malformed shape, not a cycle, and
    is left for other referential-integrity checks — this walk simply
    stops at it.
    """
    for start_id, step in steps_by_id.items():
        visited: set[str] = set()
        current = str(step.container_step_id) if step.container_step_id else None
        while current is not None:
            if current == start_id or current in visited:
                return start_id
            visited.add(current)
            container = steps_by_id.get(current)
            if container is None:
                break
            current = str(container.container_step_id) if container.container_step_id else None
    return None


# --- The executor ---------------------------------------------------------------


async def _execute_step_set(
    ctx: GraphRunContext,
    node_ids: set[str],
    topo_order: list[str],
    steps_by_id: dict[str, AutomationStep],
    adjacency: dict[str, list[AutomationEdge]],
    incoming: dict[str, list[AutomationEdge]],
    paths_by_step: dict[str, list[AutomationPath]],
    namespace: dict[str, Any],
    results: dict[str, Any],
    executor: StepExecutor,
    *,
    outer: bool = False,
) -> int:
    """Dispatch every step in *topo_order* (all members of *node_ids*):
    condition pruning + fan-in + namespace bookkeeping, mutating
    *namespace*/*results* IN PLACE. Returns the number of action/delivery
    steps actually dispatched — INCLUDING, transitively, every action/
    delivery step dispatched inside any ``for_each`` loop reached along the
    way (``_run_for_each_loop`` returns its
    own per-iteration dispatch total, which is folded into this count
    rather than discarded — see the ``FOR_EACH`` branch below).

    Shared by BOTH the outer graph pass and a ``for_each`` loop body (once
    per iteration) — the two differ only in which
    node_ids/topo_order/namespace/results they're called with; the dispatch
    mechanics (condition evaluation, fan-in shaping, the read-only ceiling
    around every ai_step, ``for_each`` recursion for a NESTED loop check)
    are identical, which is exactly what makes the ceiling's "fires on every
    ai_step in every iteration" invariant hold structurally rather than by
    convention — a loop body's ai_step dispatch runs through the SAME
    ``ceiling_context`` line as the outer pass's, not a reimplementation of
    it.

    *results* may be pre-seeded (e.g. the outer pass's ``{root_id:
    trigger_context}``) — a *topo_order* entry already present in *results*
    is skipped (already has a value, nothing to dispatch).

    A *topo_order* entry with NO incoming edges within *node_ids* is an
    ENTRY node (e.g. the first step(s) of a ``for_each`` body — there is no
    "root" edge feeding it; its context comes from the namespace's
    ``{each.*}``, not fan-in) and always dispatches with ``upstream=None`` —
    distinct from "pruned", which means a node WITH incoming edges that all
    lost their branch (condition pruning propagates transitively from
    there).
    """
    # ``outer`` marks the graph's top-level pass (never a
    # for_each iteration): only its steps' outputs are kept for a Continue,
    # and only its steps are replayed from one.
    replay = ctx.plan.replay_outputs if outer and ctx.plan is not None else {}
    outcomes_selected: dict[str, str | None] = {}
    pruned: set[str] = set()
    executed = 0

    for sid in topo_order:
        if sid in results:
            continue
        step = steps_by_id[sid]

        incoming_edges = [e for e in incoming.get(sid, ()) if str(e.from_step_id) in node_ids]

        if not incoming_edges:
            active_edges: list[AutomationEdge] = []
            upstream_pairs: list[tuple[AutomationStep, Any]] = []
        else:
            active_edges = []
            for edge in incoming_edges:
                src_id = str(edge.from_step_id)
                if src_id in pruned:
                    continue
                if edge.outcome_key is not None:
                    if outcomes_selected.get(src_id) == edge.outcome_key:
                        active_edges.append(edge)
                    # else: this branch was not taken — edge stays inactive.
                else:
                    active_edges.append(edge)

            if not active_edges:
                # No live path reaches this step (every incoming edge was
                # pruned/lost its branch). Its own outgoing edges will, in
                # turn, find no active incoming edge either, so pruning
                # propagates transitively through the topological walk.
                pruned.add(sid)
                continue

            upstream_pairs = [
                (steps_by_id[str(e.from_step_id)], results[str(e.from_step_id)])
                for e in active_edges
            ]

        if step.role == StepRole.CONDITION:
            result, outcome_key = _evaluate_condition(ctx, step, namespace, paths_by_step)
            results[sid] = result
            outcomes_selected[sid] = outcome_key
            if step.output_key:
                namespace[step.output_key] = result
            continue

        if step.role == StepRole.TRIGGER:
            # A second trigger reachable from the root's subgraph shouldn't
            # occur in a well-formed graph (each trigger owns its own
            # subgraph) but is handled defensively rather than
            # crashing: treat it like the root, contributing its own params
            # as its "result", no dispatch. HEALING
            # ``_step_effective_trigger_params``, not the generic
            # ``_step_effective_params`` — this is a TRIGGER step's own
            # schedule params, same as the root's own ``namespace["trigger"]``
            # below.
            result = dict(_step_effective_trigger_params(ctx, step))
            results[sid] = result
            if step.output_key:
                namespace[step.output_key] = result
            continue

        if step.role == StepRole.FOR_EACH:
            # Execute the loop for real (see _run_for_each_loop). A nested for_each is rejected
            # INSIDE that call, once its own body is known — not here.
            if sid in replay:
                o1_result, loop_dispatched = replay[sid], 1
                ctx.record.record_output(sid, o1_result)
            else:
                o1_result, loop_dispatched = await _run_for_each_loop(
                    ctx, step, steps_by_id, adjacency, incoming, paths_by_step, namespace, executor
                )
                if outer:
                    ctx.record.record_output(sid, o1_result)
            results[sid] = o1_result
            if step.output_key:
                namespace[step.output_key] = o1_result
            # A loop's dispatchable work lives
            # INSIDE its body, not on the loop node itself — without folding
            # the body's own per-iteration dispatch count into THIS pass's
            # tally, an automation whose only dispatchable work sits inside a
            # for_each always reported executed=0, which (a) fired the
            # zero-dispatch WARN on every healthy run and (b) — since
            # recovery is gated on executed > 0 — meant a prior
            # status=error/last_error was NEVER cleared even after a fully
            # successful run.
            executed += loop_dispatched
            continue

        # action (ai_step) / delivery — the two genuinely "dispatchable" roles.
        if sid in replay:
            # Continue: a step that finished in the failed run
            # keeps its stored output and is not run (or delivered) again.
            results[sid] = replay[sid]
            executed += 1
            # Carried into this run's own record: if THIS run fails too, its
            # Continue still keeps the step.
            ctx.record.record_output(sid, replay[sid])
            if step.output_key:
                namespace[step.output_key] = replay[sid]
            continue
        resolved_params = _resolve_params(_step_effective_params(ctx, step), namespace)
        upstream_value = _shape_fan_in(upstream_pairs)

        if step.role == StepRole.ACTION:
            # Structural safety guarantee: the ceiling is
            # applied HERE, by the engine, around every ai_step dispatch —
            # not left to whichever step_executor is plugged in. This holds
            # for the real default executor (which ALSO wraps its own
            # Supervisor call via the reused `_execute_ai_step` — the nested
            # `ceiling_context` calls are idempotent, just re-pushing the
            # same value) AND for a test's fake executor, which is exactly
            # what makes "ceiling active for every ai_step" assertable
            # without touching the Supervisor at all. Because a for_each
            # body's ai_step dispatch runs through this SAME line (this
            # function is called once per iteration — see
            # _run_for_each_loop), the ceiling fires on every ai_step in
            # every iteration, never hoisted out of the loop.
            async with ceiling_context(_step_ceiling(ctx, step)), _step_scope(ctx, step):
                result = await executor(ctx, step, resolved_params, upstream_value)
        else:
            result = await executor(ctx, step, resolved_params, upstream_value)

        executed += 1
        results[sid] = result
        if outer:
            ctx.record.record_output(sid, result)
        if step.output_key:
            namespace[step.output_key] = result

    return executed


async def _run_for_each_loop(
    ctx: GraphRunContext,
    loop_step: AutomationStep,
    steps_by_id: dict[str, AutomationStep],
    adjacency: dict[str, list[AutomationEdge]],
    incoming: dict[str, list[AutomationEdge]],
    paths_by_step: dict[str, list[AutomationPath]],
    namespace: dict[str, Any],
    executor: StepExecutor,
) -> tuple[list[Any], int]:
    """Execute a ``for_each`` step's body once per resolved list item.
    Returns ``(o1, dispatched)`` — ``o1`` is the loop's
    result, an ORDERED list, one entry per iteration;
    ``dispatched`` is the TOTAL number of action/delivery steps actually
    dispatched across every iteration (the
    caller folds this into its own running tally; see
    ``_execute_step_set``'s ``FOR_EACH`` branch). *namespace* is the
    CALLER's namespace at the point the loop step was reached (already
    carries ``trigger`` + every ancestor's ``output_key`` registered so
    far) — copied fresh per iteration with ``each`` bound, never mutated
    here.
    """
    body_ids = {sid for sid, s in steps_by_id.items() if s.container_step_id == loop_step.id}

    # --- Q: nested loops are rejected — an execution-side limit (the schema
    # permits nesting; the available_roots already supports it), not a
    # modelling one. {each.*} can't disambiguate an inner loop's item from an
    # outer one once nested (available_roots makes `each` available if ANY
    # enclosing container is a for_each, with no way to reach the outer
    # item), and caps would multiply (10 x 10 = 100 LLM calls on an
    # unattended run). Checked BEFORE any resolution/dispatch work — cheap,
    # structural, and the whole point is to fail before doing anything.
    nested = [sid for sid in body_ids if steps_by_id[sid].role == StepRole.FOR_EACH]
    # container_step_id is not the ONLY way a
    # for_each can end up reachable from inside this loop's body — a body
    # member's OWN outgoing edge can point at a for_each that
    # container_step_id never marked as contained at all. Under the current
    # dispatch model (body dispatch is driven purely by `body_ids`, i.e.
    # container membership) that for_each would otherwise be structurally
    # ORPHANED from the loop rather than truly nested — dispatched nowhere
    # this pass, or dispatched once elsewhere fully disconnected from `each`
    # — which is exactly the "wired nesting via an edge instead of proper
    # containment" shape the nesting rule ({each.*} can't
    # disambiguate; caps would multiply) is meant to forbid. BFS forward
    # from every body member over ALL edges (a `visited` set makes this
    # cycle-safe — an edge cycle is separately storable, see the module
    # docstring) to find anything escaping the body boundary; flag it if
    # it's a for_each. `.get()` on `steps_by_id` rather than indexing:
    # a dangling edge target here is a DIFFERENT malformed shape (unrelated
    # referential integrity), not this check's job — skip it rather than
    # raising a raw KeyError.
    visited: set[str] = set(body_ids)
    frontier = list(body_ids)
    while frontier:
        cur = frontier.pop()
        for edge in adjacency.get(cur, ()):
            nxt = str(edge.to_step_id)
            if nxt in visited:
                continue
            visited.add(nxt)
            frontier.append(nxt)
            if nxt not in body_ids:
                escaped_step = steps_by_id.get(nxt)
                if escaped_step is not None and escaped_step.role == StepRole.FOR_EACH:
                    nested.append(nxt)
    if nested:
        raise AutomationGraphUnsupportedError(
            "This automation contains a nested loop (a for_each inside another "
            "for_each's body), which is not supported."
        )

    # --- S: list_ref must resolve to an actual list. `resolve_raw` preserves
    # the resolved value's native type (unlike `resolve`, which always
    # stringifies) — see that function's docstring for why this step needs
    # it. A non-string `list_ref` (malformed data — the parameter_schema
    # types it "string") is passed through as-is rather than resolved.
    raw_list_ref = _step_effective_params(ctx, loop_step).get("list_ref")
    resolved_list = (
        variables.resolve_raw(raw_list_ref, namespace)
        if isinstance(raw_list_ref, str)
        else raw_list_ref
    )
    if not isinstance(resolved_list, list):
        # NEVER the resolved VALUE — only its type name (it may
        # be large or sensitive, e.g. a webhook payload). A resolved STRING
        # is deliberately included in this rejection, not coerced: Python
        # iterates a string one character at a time, so a mis-wired scalar
        # would otherwise silently fire up to hard_ceiling nonsense LLM
        # calls on an unattended run instead of failing loudly here.
        raise AutomationLoopListRefError(loop_step.id, type(resolved_list).__name__)

    # --- R: cap resolution — min(user item_cap ?? block default_item_cap,
    # block hard_ceiling), defensively falling back to sane constants if the
    # admin block's own config is missing/malformed.
    block = loop_step.block
    config = (block.config if block else None) or {}
    caps = (block.caps if block else None) or {}
    default_item_cap = _coerce_positive_int(
        config.get("default_item_cap"),
        label="default_item_cap",
        automation_id=ctx.automation.id,
        step_id=loop_step.id,
    )
    if default_item_cap is None:
        default_item_cap = DEFAULT_AUTOMATION_LOOP_ITEM_CAP
    hard_ceiling = _coerce_positive_int(
        caps.get("hard_ceiling"),
        label="hard_ceiling",
        automation_id=ctx.automation.id,
        step_id=loop_step.id,
    )
    if hard_ceiling is None:
        hard_ceiling = DEFAULT_AUTOMATION_LOOP_HARD_CEILING

    user_item_cap = _coerce_positive_int(
        _step_effective_params(ctx, loop_step).get("item_cap"),
        label="item_cap",
        automation_id=ctx.automation.id,
        step_id=loop_step.id,
    )
    base_cap = user_item_cap if user_item_cap is not None else default_item_cap
    effective_cap = min(base_cap, hard_ceiling)
    if user_item_cap is not None and user_item_cap > hard_ceiling:
        # Silently honouring LESS than the user asked for is a quiet
        # surprise — WARN, naming both numbers.
        logger.warning(
            "Automation %s for_each step %s: item_cap %d exceeds the block's "
            "hard_ceiling %d — clamped to %d",
            ctx.automation.id,
            loop_step.id,
            user_item_cap,
            hard_ceiling,
            effective_cap,
        )

    total_items = len(resolved_list)
    if total_items > effective_cap:
        logger.warning(
            "Automation %s for_each step %s: list has %d item(s), truncated "
            "to the effective cap of %d",
            ctx.automation.id,
            loop_step.id,
            total_items,
            effective_cap,
        )
        items = resolved_list[:effective_cap]
    else:
        items = resolved_list

    # --- body topology — computed ONCE; identical across every iteration.
    # `_topological_order` scopes its own in_degree/adjacency traversal to
    # `body_ids` internally, so passing the GLOBAL adjacency/incoming dicts
    # (already built by the caller) is correct without re-filtering here.
    body_topo_order = _topological_order(body_ids, adjacency, incoming, steps_by_id)
    # A sink = a body step with NO outgoing edge to ANOTHER body member
    # ("the body step with no outgoing edge inside the
    # container"). Ordered deterministically for a stable multi-sink dict
    # key iteration order (mirrors `_topological_order`'s own tie-break).
    sink_ids = sorted(
        (
            sid
            for sid in body_ids
            if not any(str(e.to_step_id) in body_ids for e in adjacency.get(sid, ()))
        ),
        key=lambda sid: (steps_by_id[sid].position or 0, sid),
    )

    o1: list[Any] = []
    failures = 0
    causes: list[BaseException] = []
    total_dispatched = 0
    for idx, item in enumerate(items):
        iter_namespace = dict(namespace)
        iter_namespace["each"] = item
        iter_results: dict[str, Any] = {}
        try:
            iter_dispatched = await _execute_step_set(
                ctx,
                body_ids,
                body_topo_order,
                steps_by_id,
                adjacency,
                incoming,
                paths_by_step,
                iter_namespace,
                iter_results,
                executor,
            )
        except (
            AutonomyCeilingError,
            OAuthConsentRequired,
            CredentialRequired,
            # The target refused the OWNER's credential - it describes
            # the account, not the item: the next item would send the same
            # stale password (an AD account would lock).
            CredentialRefused,
            ServiceCredentialRejectedError,
            _UnattendedRunNeedsAttention,
            UndeclaredToolError,
            RBACDeniedError,
            SkillUnavailableError,
        ):
            # These escape the loop's per-item absorption
            # (`UndeclaredToolError`, `RBACDeniedError`,
            # `SkillUnavailableError`, `CredentialRequired`): without that, an RBAC
            # denial (or, now, a disabled-skill/persona denial, or a per-user static credential the
            # owner hasn't stored yet) from a `library_skill` ai_step
            # inside a loop body would be silently reclassified as "item N
            # failed" instead of escaping to run_graph's own matching
            # branch. `CredentialRequired` is a plain `Exception` subclass
            # (deliberately NOT an `OAuthConsentRequired` subclass — see
            # `backend/services/mcp_credentials.py`), so it needs its own
            # entry here rather than riding along with OAuthConsentRequired's;
            # once it escapes this loop it lands in run_graph's own generic
            # `except Exception` matrix, same as a non-loop ai_step raising
            # it directly — ARCHITECTURE.md's Static Credential Auth section
            # already documents that as the account-level "automations don't
            # pause for a missing per-user credential" behaviour; this carve-out
            # only makes the FOR_EACH loop body consistent with that
            # documented top-level behaviour, rather than silently absorbing
            # it as a per-item failure one level below it.
            # The per-iteration absorption below is for
            # failures that are genuinely about THIS ITEM. All error-matrix
            # exceptions in this tuple (see the module docstring's "Error
            # matrix" section) are plain `Exception` subclasses, so without
            # this carve-out-within-a-carve-out a ceiling denial, an expired
            # OAuth grant, a revoked declared tool, or a disabled skill/persona
            # raised inside a loop body was silently reclassified as "item N
            # failed": the run kept going, `status` stayed `active` with no
            # `last_error`, and delivery still fired — the safety denial was
            # invisible. These describe the RUN, the ACCOUNT, or a SAFETY
            # BOUNDARY, not the item, so they ESCAPE here and are
            # handled by run_graph's own matrix (identically to a non-loop
            # step raising them directly) — never reaching the generic
            # `except Exception` below. `BaseException`
            # (`CancelledError`/`KeyboardInterrupt`) was never caught here
            # in the first place and keeps escaping unchanged.
            raise
        except Exception as exc:
            # Absorb everything else — including
            # LLMTransientError: a provider blip on item 12 is exactly the
            # independent, item-local failure this absorption exists for (a SYSTEMIC
            # outage fails every iteration, which the all-failed guard
            # below already catches). Never the raw exception in the log —
            # only its type name (same sanitized discipline as the rest of
            # this module).
            failures += 1
            causes.append(exc)
            reason = type(exc).__name__
            logger.warning(
                "Automation %s for_each step %s iteration %d/%d failed (%s) "
                "— recording an error entry and continuing to the next item",
                ctx.automation.id,
                loop_step.id,
                idx,
                total_items,
                reason,
            )
            # This entry is DELIVERED
            # content (it reaches the owner's chat via a downstream
            # delivery step) — an internal exception CLASS NAME (e.g.
            # "AutonomyCeilingError") has already leaked to a real user
            # this way. The class name stays in the log line above
            # (sanitized-error discipline); the entry gets a generic,
            # user-safe marker instead.
            o1.append({"error": AUTOMATION_LOOP_ITEM_ERROR_MARKER})
            continue

        total_dispatched += iter_dispatched
        # A body sink pruned on EVERY branch (no active edge reaches it)
        # is not in `iter_results` -> `pairs=[]` -> `_shape_fan_in([])` ->
        # `None`. This is a LEGITIMATE "no result" for this iteration
        # (the "one entry per iteration" contract still holds —
        # it's just an entry with nothing in it) and is NOT a failure
        # (nothing threw, `failures` is untouched) — so an all-pruned loop
        # can never trip the all-failed guard below, deliberately: it is
        # the same "notify only when X" shape `_run_reachable_subgraph`
        # already treats as legitimate at the top level, just repeated per
        # item. `_is_no_result` (fix 3, `_default_step_executor`'s delivery
        # guard) is what keeps an all-``None`` result from being delivered as
        # literal junk like "[None, None, None]".
        pairs = [(steps_by_id[sid], iter_results[sid]) for sid in sink_ids if sid in iter_results]
        o1.append(_shape_fan_in(pairs))

    # Guard: if EVERY iteration failed, fail the run — otherwise a wholly
    # broken loop would deliver an empty digest and report success. An empty
    # `items` list (legitimate zero-iteration run) is NOT this
    # case — `items` is falsy, so the guard never fires for it.
    if items and failures == len(items):
        raise AutomationLoopAllIterationsFailedError(
            loop_step.id, attempted=len(items), causes=causes
        )

    return o1, total_dispatched


# --- The executor ---------------------------------------------------------------


async def _run_reachable_subgraph(
    ctx: GraphRunContext,
    root_trigger_step: AutomationStep,
    trigger_context: dict[str, Any],
    steps: list[AutomationStep],
    edges: list[AutomationEdge],
    paths_by_step: dict[str, list[AutomationPath]],
    executor: StepExecutor,
) -> int:
    """The pure graph-walk: reachability + topological dispatch + condition
    pruning + fan-in + namespace bookkeeping (``for_each`` execution is
    ``_execute_step_set``/``_run_for_each_loop`` above).
    Raises on any failure — ``run_graph`` maps exceptions to the error
    matrix. Returns the number of action/delivery steps actually dispatched
    (may be zero — see the bottom of this function)."""
    steps_by_id: dict[str, AutomationStep] = {str(s.id): s for s in steps}
    root_id = str(root_trigger_step.id)

    # A containment cycle (self- or mutual)
    # must fail loudly, not silently orphan every step it involves — see
    # `_detect_containment_cycle`'s docstring. Checked once, up front, for
    # the WHOLE automation, independent of which for_each (if any) would
    # otherwise trigger this pass — a cycle between two plain ACTION steps
    # is just as invisible as one between two for_each steps, since neither
    # is reachable through `top_level` nor claimed as any real loop's body.
    cycle_step_id = _detect_containment_cycle(steps_by_id)
    if cycle_step_id is not None:
        raise AutomationGraphMalformedError(
            f"automation graph has a containment cycle involving step "
            f"{cycle_step_id} — a step's container_step_id chain must "
            "terminate at a step with no container"
        )

    adjacency: dict[str, list[AutomationEdge]] = defaultdict(list)
    incoming: dict[str, list[AutomationEdge]] = defaultdict(list)
    for edge in edges:
        adjacency[str(edge.from_step_id)].append(edge)
        incoming[str(edge.to_step_id)].append(edge)

    reachable = _reachable_from(root_id, adjacency)

    # A dangling edge (references a step id that isn't part of this
    # automation) must fail clearly here, before `_topological_order` — its
    # `_sort_key` indexes `steps_by_id[sid]` directly and would raise a raw
    # KeyError for any unknown id in `reachable`.
    unknown = reachable - steps_by_id.keys()
    if unknown:
        raise AutomationGraphMalformedError(
            f"automation graph references unknown step id(s) {sorted(unknown)} "
            "— an edge points to a step that is not part of this automation"
        )

    # Exclude for_each BODY members from the OUTER pass — a
    # body step is dispatched only via its container's own per-iteration
    # call (_run_for_each_loop), never directly here. Under well-formed data
    # this filter is a no-op (a body step has no edge connecting it to
    # anything outside its own container — see the module docstring's
    # "for_each execution" section), but it guarantees a body step can never
    # be double-dispatched via a stray/malformed outer edge in addition to
    # its container's iteration dispatch.
    top_level = {sid for sid in reachable if steps_by_id[sid].container_step_id is None}

    topo_order = _topological_order(top_level, adjacency, incoming, steps_by_id)

    # results[step_id] = that step's captured output (raw value — the
    # namespace only stores the SUBSET that has an output_key; results
    # stores every executed step's value so fan-in can look up ANY direct
    # predecessor's result, output_key or not).
    results: dict[str, Any] = {root_id: trigger_context}
    namespace: dict[str, Any] = {"trigger": trigger_context}
    # The root trigger is also referenceable by its own output_key, not just as
    # `{trigger.*}` — the `available_roots` reports it as available, so a
    # reference that VALIDATES must also resolve. Without this the token was
    # left literal and leaked verbatim into the LLM prompt.
    # Non-root steps register theirs after they execute, below.
    if root_trigger_step.output_key:
        namespace[root_trigger_step.output_key] = trigger_context

    executed = await _execute_step_set(
        ctx,
        top_level,
        topo_order,
        steps_by_id,
        adjacency,
        incoming,
        paths_by_step,
        namespace,
        results,
        executor,
        outer=True,
    )

    # A run that dispatches zero steps is NOT necessarily malformed — a
    # "notify me only when X" graph (trigger -> condition -> (yes: delivery),
    # no `no` branch at all) legitimately dispatches nothing every time the
    # condition evaluates false. Failing the run for this shape was itself a
    # regression (it has no dedicated exception handler, so it fell through
    # to the generic `except Exception` — no owner notification — and
    # `scheduler.py` only recomputes `next_run_at` when `status == ACTIVE`,
    # so one false evaluation left the automation `status=error` with
    # `next_run_at=NULL`: silently dead until manually resumed). A zero-
    # dispatch run instead completes normally; it's just logged loudly so
    # it's never silent, and `run_graph` deliberately leaves any pre-existing
    # `status`/`last_error` untouched rather than reporting a clean success.
    if executed == 0:
        logger.warning(
            "Automation %s (graph) dispatched zero steps on this run — every "
            "path from fired trigger step %s was pruned (e.g. a condition "
            "evaluated false with no matching branch). This can be a "
            "legitimate 'notify only when X' shape; if unexpected, check the "
            "condition outcome keys against the automation's edges.",
            ctx.automation.id,
            root_trigger_step.id,
        )

    return executed


async def _deliver_run_failure_message(
    db: AsyncSession,
    *,
    automation_id: UUID,
    owner_id: UUID,
    display_name: str,
    delivery_chat_step_id: UUID | None,
    automation_run_id: UUID,
    message: str,
) -> None:
    """Give a FAILED run its own per-run delivery thread, mirroring what a
    successful run's own ``delivery/chat`` step already does.

    Before this change, every one of ``run_graph``'s except branches below
    delivered *message* into the MONITORING conversation only — a failed
    run never reached its own ``delivery/chat`` step, so it never created a
    delivery conversation and never wrote an ``automation_run_deliveries``
    row, leaving the run invisible to both the deliveries list
    (``GET /api/automations/deliveries``, the thread strip's data) and ``list_conversations``'s own
    delivery join. This makes every failure branch ALSO post *message* — the
    SAME, already-sanitized, reason-specific text each branch already
    computed for the monitoring thread (RBAC denied / policy blocked /
    clarification needed / a generic, internals-free error — see each
    branch's own comment for which) — into a brand-new conversation, exactly
    like a real ``per_run`` delivery would, so a failed run gets "one
    delivery thread per run" symmetrically with a successful one.

    A no-op when the automation has no ``delivery/chat`` step at all
    (*delivery_chat_step_id* is ``None``) — there is no step to attribute a
    delivery to (``automation_run_deliveries.step_id`` is NOT NULL) and the
    monitoring conversation already carries the failure, so nothing is
    lost.

    Reuses ``_deliver_message`` (SAVEPOINT-wrapped, never re-raises) and
    ``_pin_delivery_persona`` (same posture). ``insert_automation_run_delivery``
    itself has NO
    try/except of its own (only a SAVEPOINT around its ``ON CONFLICT``
    INSERT — a conflict OTHER than the one that clause targets still
    propagates), and ``create_conversation`` runs outside any savepoint —
    both are handled here explicitly instead (the ``try`` below, and the
    guarded commit at the end), not assumed safe by construction.

    **Ordering invariant this function relies on ("held
    under scrutiny"): every caller invokes this AFTER its own branch has
    already called ``close_automation_run`` and committed** (see
    ``run_graph``'s except branches below — each one's own
    ``await db.commit()`` precedes its `_deliver_run_failure_message` call).
    The run row is therefore ALREADY durably finalized by the time this
    function does any work of its own — everything from here on
    (conversation, pin, message, delivery row) is a separate, later
    transaction that cannot mask the run's own error or leave the run
    un-finalized; a failure in THIS function's own commit below is caught
    and logged, never re-raised, for exactly that reason — there is
    nothing left for a raise to protect.

    **The delivery row must be committed,
    not left for an implicit rollback.** Before this fix, every caller
    below returned immediately after this function without an intervening
    commit — `manual_run.py` only releases the advisory lock and closes
    the session (no commit); `scheduler.py` commits only when
    ``instance.status == AutomationStatus.ACTIVE``, which a failed run
    never satisfies — so the conversation and message (each committed
    independently by ``create_conversation``/``persist_assistant_message``)
    survived, but the ``automation_run_deliveries`` row inserted via
    ``insert_automation_run_delivery``'s SAVEPOINT sat in the still-open
    ambient transaction and was silently rolled back on session teardown.
    The thread existed but was invisible to ``GET /api/automations/
    deliveries`` and ``list_conversations``'s delivery join. Fixed with an
    explicit, guarded ``db.commit()`` as this function's last act.

    A no-op when the automation has no ``delivery/chat`` step at all
    (*delivery_chat_step_id* is ``None``) — there is no step to attribute a
    delivery to (``automation_run_deliveries.step_id`` is NOT NULL) and the
    monitoring conversation already carries the failure, so nothing is
    lost. Called from every except branch AFTER that branch's own
    ``await db.rollback()`` — so, per this module's "locals only" discipline
    (see ``run_graph``'s own comment above ``trigger_step_pairs``), every
    argument here is a plain pre-captured value, never a live ORM
    attribute read off ``automation``/``instance``.
    """
    if delivery_chat_step_id is None:
        return
    try:
        conv = await create_conversation(db, owner_id, title=display_name)
    except Exception:
        # create_conversation runs outside any
        # savepoint (unlike insert_automation_run_delivery below) — a
        # failed commit here would otherwise leave the session in an
        # aborted transaction, and the caller's own next statement
        # (`manual_run.py`/`scheduler.py`'s `release_run_lock`) would raise
        # PendingRollbackError instead of releasing the advisory lock.
        # Rolling back here is always safe: per this function's own
        # ordering invariant, the run itself already committed before this
        # function was ever called.
        await db.rollback()
        logger.exception(
            "Failed to create a failure delivery thread for automation run %s",
            automation_run_id,
        )
        return
    await _pin_delivery_persona(db, conv.id, automation_id, owner_id)
    await _deliver_message(db, conv, message, automation_run_id=automation_run_id)
    try:
        await insert_automation_run_delivery(
            db, run_id=automation_run_id, step_id=delivery_chat_step_id, conversation_id=conv.id
        )
        await db.commit()
    except Exception:
        # Mirrors the create_conversation except
        # block's own rollback above — a failed commit here otherwise
        # leaves the session in PendingRollbackError, and the caller's own
        # next statement (`manual_run.py`/`scheduler.py`'s
        # `release_run_lock`) would raise instead of releasing the
        # session-level advisory lock, stranding it until the connection
        # recycles (every subsequent "Run now"/scheduled tick on this
        # automation 409s until then). Safe for the same ordering-invariant
        # reason as the sibling rollback: the run itself already committed
        # before this function was ever called.
        await db.rollback()
        logger.exception(
            "Failed to commit the failure delivery row for automation run %s",
            automation_run_id,
        )


async def run_graph(
    db: AsyncSession,
    automation: Automation,
    instance: AutomationInstance,
    root_trigger_step: AutomationStep,
    *,
    trigger: str = AutomationTrigger.SCHEDULED,
    extra_context: dict[str, Any] | None = None,
    step_executor: StepExecutor | None = None,
    rerun: RerunPlan | None = None,
) -> None:
    """Run the graph (``_run_graph``, below), then end the run's
    execution-environment sessions (``run_finished``) —
    however the run ended, returned or raised. The run's id is minted here
    so the sessions its steps start (owned by it, through
    ``backend.environments.context``) can be found when it is over. Best
    effort: ending them never changes how the run ended; the orchestrator's
    reconcile ends any a crash left behind.

    a run that FAILS with a retryable code keeps what ↻ Retry and
    Continue need (``_store_run_state``, after the run is closed and its
    failure delivered); a run started by Retry/Continue (*rerun*) is linked to
    the run it redoes."""
    automation_run_id: UUID = uuid4()
    record = RunRecord()
    # Read now: every failure branch of `_run_graph` rolls the session back,
    # which expires `instance`.
    owner_id: UUID | None = getattr(instance, "user_id", None)
    try:
        # Files the run's steps deliver out of /work/out are
        # attached to the run's output and to its chat deliveries.
        registry = RunOutputFiles()
        if rerun is not None and rerun.kind == RERUN_CONTINUE:
            # The files finished steps delivered are not
            # produced again; their attachment rows are registered afresh.
            registry.add([RunFile(attachment_id=i, name=n) for i, n in rerun.replay_files])
        # The run's connections and calls belong to its owner's run.
        with (
            run_files(registry),
            rejected_services_scope(),
            holder_scope(
                Holder(
                    kind=HolderKind.AUTOMATION_RUN,
                    user_id=owner_id,
                    run_id=automation_run_id,
                    label="automation run",
                )
            ),
        ):
            await _run_graph(
                db,
                automation,
                instance,
                root_trigger_step,
                trigger=trigger,
                extra_context=extra_context,
                step_executor=step_executor,
                automation_run_id=automation_run_id,
                record=record,
                rerun=rerun,
            )
        record.files = [(f.attachment_id, f.name) for f in registry.files]
        await _store_run_state(db, automation_run_id, owner_id, record, rerun)
    finally:
        await _end_run_sessions(automation_run_id)


async def _store_run_state(
    db: AsyncSession,
    run_id: UUID,
    owner_id: UUID | None,
    record: RunRecord,
    rerun: RerunPlan | None,
) -> None:
    """After a run is over: keep a failed run's state for Retry / Continue
    and re-assert a rerun's link. Never raises — the run's
    outcome stands whatever happens here."""
    if owner_id is None:
        return
    try:
        if rerun is not None:
            await link_rerun_run(
                db,
                run_id,
                retry_of=rerun.source_run_id if rerun.kind == RERUN_RETRY else None,
                continue_of=rerun.source_run_id if rerun.kind == RERUN_CONTINUE else None,
            )
        failure = record.failure
        if failure is not None and not isinstance(failure, asyncio.CancelledError):
            await store_failed_run_state(
                db,
                run_id=run_id,
                owner_id=owner_id,
                error_code=run_error_code(failure),
                record=record,
            )
    except Exception:
        await db.rollback()
        logger.exception("Could not store the retry state of automation run %s", run_id)


async def _end_run_sessions(automation_run_id: UUID) -> None:
    """End the run's live environment sessions and delete their sandboxes.
    Never raises."""
    try:
        ended = await environment_sessions.end_run_sessions(automation_run_id)
        await environment_sessions.remove_sandboxes(ended, EnvironmentSessionEndReason.RUN_FINISHED)
    except Exception:  # noqa: BLE001 - the run's outcome stands; the reconcile is the backstop
        logger.warning(
            "could not end the environment sessions of automation run %s",
            automation_run_id,
            exc_info=True,
        )


async def _run_graph(
    db: AsyncSession,
    automation: Automation,
    instance: AutomationInstance,
    root_trigger_step: AutomationStep,
    *,
    trigger: str = AutomationTrigger.SCHEDULED,
    extra_context: dict[str, Any] | None = None,
    step_executor: StepExecutor | None = None,
    automation_run_id: UUID,
    record: RunRecord | None = None,
    rerun: RerunPlan | None = None,
) -> None:
    """Execute the subgraph reachable from ``root_trigger_step``, as
        ``instance``.

        THE live entry point (see module docstring) — ``run_automation``
        (``backend/automations/runner.py``) is its sole caller, after resolving
        *root_trigger_step* and the structural check.
        Mirrors ``run_automation``'s old contract closely: mutates *instance*
        (status, last_run_at) in-place — the ONLY place this state lives, since
        migration 0094 dropped the blueprint's own now-superseded
        columns; next_run_at is NEVER touched here — the
        per-trigger-step cursor, recomputed by the scheduler after a successful
        run. Commits via the caller's own *db* session.

        ``root_trigger_step`` — the fired trigger: the run root,
        always a BLUEPRINT ``AutomationStep`` (steps are definition-level; only
        their runtime state is instance-scoped). Its EFFECTIVE params (the
        blueprint's own ``params`` overlaid by the matching
        ``automation_instance_steps`` row, HEALED via ``effective_trigger_params``
    see that function's own docstring for the legacy
        single-key overlay it heals, and ``effective_step_params``'s for the
        generic overlay rule it wraps), merged with ``extra_context`` (e.g. a
        webhook payload — mirrors ``run_automation``'s ``extra_context``
        handling), become ``namespace["trigger"]``.

        **Run history.** A fresh ``automation_runs``
        row is opened (``status='running'``) the moment enough is known to open
        one meaningfully (owner resolved, root step resolved) — the SAME UUID
        already minted as this run's message-tagging token
        (``automation_run_id`` — see the module's
        "Monitoring vs. delivery" section on ``runner.py``) is reused as the
        row's own primary key, so ``messages.automation_run_id``'s FK
        (migration 0092) refers to exactly the run that produced each tagged
        message — not a second, parallel identifier. The row is CLOSED (status/
        error/token_usage/finished_at) at every one of this function's return
        points — the OAuth/ceiling/RBAC/etc. except-branches below, and the
        success path at the bottom — mirroring ``_execute_ai_step``'s own
        per-call ``finally``-based audit write, one level up (per-RUN instead of
        per-call). The two STRUCTURAL pre-flight checks just below (owner
        missing; ``root_trigger_step`` not found among this automation's own
        steps) run BEFORE any run row is opened — both are defensive/
        unreachable in practice (see their own log lines), and produce no run
        history, exactly as they produce no conversation activity either.

        ``token_usage`` closed onto the row is ``ctx.token_usage`` accumulated
        live by every ai_step dispatch this run makes (see
        ``GraphRunContext``'s docstring for why this beats re-querying
        ``audit_tool_calls`` after the fact) — ``None`` when the run dispatched
        zero ai_steps (e.g. every branch was pruned, or the run failed before
        reaching one).

        ``step_executor`` — defaults to ``_default_step_executor`` (the real
        ai_step/delivery dispatch, reusing ``runner.py``'s primitives). Tests
        inject a fake to drive constructed graphs with no LLM calls — see the
        module docstring's Testability section.
    """
    executor = step_executor or _default_step_executor

    owner_id: UUID = instance.user_id
    owner = await get_user_by_id(db, owner_id)
    if owner is None:
        logger.error(
            "Automation %s references non-existent user %s — marking error",
            automation.id,
            owner_id,
        )
        instance.status = AutomationStatus.ERROR
        instance.last_error = AUTOMATION_GENERIC_ERROR_MESSAGE
        await db.commit()
        return
    if not owner.active:
        # An automation runs only while its owner is active. Nothing is written to
        # the instance: there is nothing to repair when the owner is reactivated.
        logger.info("Automation %s not run: its owner %s is deactivated", automation.id, owner_id)
        return

    # The EFFECTIVE role (direct, or via a members-are-admins group) - what a chat
    # turn records too. `db` already holds its transaction (the owner load above).
    user_role_name: str = (
        UserRole.ADMIN.value if (await effective_flags(db, owner)).is_admin else owner.role
    )

    conversation = await _get_or_create_conversation(db, instance, automation)
    # --- load the automation's full step/edge set -----------------------------
    steps: list[AutomationStep] = await load_run_graph_steps(db, automation.id)
    edges: list[AutomationEdge] = await load_automation_edges(db, automation.id)
    instance_steps: dict[UUID, AutomationInstanceStep] = await load_instance_steps_by_step_id(
        db, instance.id
    )

    # Condition outcomes — the AUTHORITATIVE branch keys.
    # Ordered by created_at/id for stable, deterministic iteration; the
    # true/false branch mapping itself is pinned by each path's `when`
    # column, not this order — see _select_outcome_key.
    paths_by_step: dict[str, list[AutomationPath]] = defaultdict(list)
    all_paths: list[AutomationPath] = await load_automation_paths(db, automation.id)
    for path in all_paths:
        paths_by_step[str(path.condition_step_id)].append(path)

    steps_by_id = {str(s.id): s for s in steps}
    resolved_root = steps_by_id.get(str(root_trigger_step.id), root_trigger_step)
    if str(resolved_root.id) not in steps_by_id:
        logger.error(
            "Automation %s run_graph called with a root_trigger_step %s not "
            "found among its own steps — marking error",
            automation.id,
            root_trigger_step.id,
        )
        instance.status = AutomationStatus.ERROR
        instance.last_error = AUTOMATION_GENERIC_ERROR_MESSAGE
        await db.commit()
        return

    # --- open this run's history row — see the
    # docstring above for why *automation_run_id* is reused, unchanged, as
    # the row's own primary key. -------------------------------------------
    await open_automation_run(
        db,
        run_id=automation_run_id,
        instance_id=instance.id,
        trigger=trigger,
        retry_of_run_id=rerun.source_run_id if rerun and rerun.kind == RERUN_RETRY else None,
        continue_of_run_id=(
            rerun.source_run_id if rerun and rerun.kind == RERUN_CONTINUE else None
        ),
    )

    # --- trigger context ---------------------------------------
    # HEALING ``effective_trigger_params``, not the generic
    # ``effective_step_params`` — *resolved_root* is always a TRIGGER step
    # (the fired root), so its own schedule params must be healed the same
    # way ``automation_out``'s render and every cursor recompute already
    # are. Without this, a legacy single-key instance overlay row rendered
    # correctly via GET/automation_out (the daily cursor, the healed
    # params) while THIS SAME row's namespace["trigger"] still showed the
    # blueprint's competing schedule key leaking through the bare merge —
    # e.g. a downstream step templating {{trigger.interval_seconds}}
    # resolved to the blueprint's stale value instead of null.
    root_instance_step = instance_steps.get(resolved_root.id)
    trigger_context: dict[str, Any] = effective_trigger_params(
        resolved_root.params, root_instance_step.params if root_instance_step is not None else None
    )
    if extra_context:
        trigger_context.update(extra_context)

    # --- autonomy ceiling -------------------------------------------------------
    # v1 MVP constraint (mirrors run_automation): all action blocks carry
    # max_autonomy='read_only'; read it from the first reachable action
    # block found, defaulting to read_only (belt-and-suspenders).
    ceiling = MaxAutonomy.READ_ONLY
    for step in steps:
        if (
            step.role == StepRole.ACTION
            and step.block is not None
            and step.block.max_autonomy
            # A personal-skill step carries its own (unrestricted) level —
            # it must not set the run's ceiling for the OTHER steps.
            and step.block.source != AiStepSource.PERSONAL_SKILL
        ):
            ceiling = step.block.max_autonomy
            break

    ctx = GraphRunContext(
        db=db,
        automation=automation,
        owner_id=owner_id,
        user_role_name=user_role_name,
        conversation=conversation,
        ceiling=ceiling,
        automation_run_id=automation_run_id,
        trigger=trigger,
        instance=instance,
        instance_steps=instance_steps,
        token_usage={"input_tokens": 0, "output_tokens": 0, "requests": 0},
        record=record if record is not None else RunRecord(),
        plan=rerun,
        writes_allowed=await automations_allow_writes(db),
    )
    # What Retry / Continue will need if this run fails — the
    # trigger it was rooted on, its input, and the graph it ran (Continue is
    # offered only while the graph still hashes to this).
    ctx.record.trigger_step_id = resolved_root.id
    ctx.record.input_context = dict(extra_context) if extra_context else None
    ctx.record.graph_fingerprint = graph_fingerprint(steps, edges, all_paths, instance_steps)
    if rerun is not None:
        # A Continue keeps the writes the failed run already made: a Retry of
        # THIS run would repeat them, and its warning must still say so.
        ctx.record.add_writes(rerun.prior_writes)

    # --- values captured BEFORE any run failure, for the except branches
    # below --------------------------------
    # Every except branch below now `await db.rollback()`s first, to clear
    # a transaction an IntegrityError raised anywhere inside the run may
    # have poisoned. SQLAlchemy expires EVERY object in the session on
    # rollback (this project's async engine uses `expire_on_commit=False`,
    # which governs commit() only — rollback() always expires), and a bare
    # attribute READ on an expired ORM object outside an explicitly
    # awaited reload raises `MissingGreenlet` (proven empirically).
    # Setting a NEW value on an expired attribute is fine
    # (no reload triggered); reading one is not. The except branches below
    # therefore read only these plain, pre-captured locals — never
    # `automation.id`/`automation.display_name`/`instance.id` — and only
    # ever SET attributes on `automation`/`instance` themselves.
    automation_id: UUID = automation.id
    # The owner's own name for the automation, else the blueprint's.
    display_name: str = effective_name(automation, instance)
    instance_id: UUID = instance.id
    # An admin blueprint (``user_id IS NULL``) runs only while a
    # persona the owner is connected to offers it. A private automation has
    # no persona link to check.
    is_shared_blueprint: bool = automation.user_id is None
    # An admin blueprint runs every ai_step as the
    # persona through which the owner reaches it. The pinned skills of its
    # library_skill steps are read now, for the same "locals only" reason as
    # everything above.
    pinned_skill_ids: list[UUID] = list(
        dict.fromkeys(
            s.block.source_skill_id
            for s in steps
            if s.block is not None
            and s.block.kind == AutomationBlockKind.ACTION
            and s.block.source == AiStepSource.LIBRARY_SKILL
            and s.block.source_skill_id is not None
        )
    )
    # An employee's OWN automation belongs to one persona; its
    # personal-skill steps' skills and a broken step are read now too (same
    # "locals only" reason).
    own_persona_id: UUID | None = automation.persona_id
    own_pinned_skill_ids: list[UUID] = list(
        dict.fromkeys(
            [
                *pinned_skill_ids,
                *(s.personal_skill_id for s in steps if s.personal_skill_id is not None),
            ]
        )
    )
    # Same reasoning for the OAuthConsentRequired branch's trigger-step
    # sweep: `steps`/`instance_steps` are read here, while both are still
    # guaranteed fresh (no rollback has happened yet), into a plain list of
    # object-reference pairs — the objects themselves stay live ORM
    # references (SET-only use post-rollback is safe), only their
    # attributes were read now rather than later.
    trigger_step_pairs: list[tuple[AutomationStep, AutomationInstanceStep | None]] = [
        (s, instance_steps.get(s.id)) for s in steps if s.role == StepRole.TRIGGER
    ]

    # The automation's own delivery/chat step, if it has one — captured as a
    # plain id for the SAME "locals only"
    # reason as `trigger_step_pairs` above: every except branch below reads
    # this AFTER `db.rollback()`, when `steps`/`.block` are expired. Picks
    # the FIRST such step found (a blueprint with more than one delivery/
    # chat step still gets exactly one failure thread, mirroring
    # ``AutomationDeliveryOut``'s own "one avatar slot" posture elsewhere in
    # this module). ``None`` when the automation has no delivery/chat step
    # at all (e.g. delivery/webhook-only, or a monitoring-only automation) —
    # every failure branch below already delivers the SAME message into the
    # monitoring conversation; this is additionally used to give a failed
    # run its own per-run delivery thread wherever there is a real delivery
    # step to attribute one to (``automation_run_deliveries.step_id`` is
    # NOT NULL — there is nothing to key a thread on otherwise).
    delivery_chat_step_id: UUID | None = next(
        (
            s.id
            for s in steps
            if s.block is not None
            and s.block.kind == AutomationBlockKind.DELIVERY
            and s.block.subtype == AutomationBlockSubtype.CHAT
        ),
        None,
    )

    start = time.monotonic()

    try:
        try:
            if is_shared_blueprint and not await owner_reaches_blueprint(
                db, automation_id, owner_id
            ):
                raise BlueprintNotOfferedError(
                    f"None of user {owner_id}'s connected personas offers blueprint {automation_id}"
                )
            if is_shared_blueprint:
                ctx.run_persona_id = await _resolve_run_persona(
                    db, automation_id, owner_id, pinned_skill_ids
                )
            elif own_persona_id is not None:
                ctx.run_persona_id = await _resolve_own_run_persona(
                    db,
                    automation_id=automation_id,
                    owner_id=owner_id,
                    persona_id=own_persona_id,
                    pinned_skill_ids=own_pinned_skill_ids,
                )
            if rerun is not None and rerun.kind == RERUN_CONTINUE:
                # A Continue is only valid for the
                # graph and the persona it was planned under; re-checked now,
                # before anything is replayed or run.
                if rerun.graph_fingerprint != ctx.record.graph_fingerprint:
                    raise RerunRefusedError(
                        "rerun_graph_edited",
                        "The automation was edited since the failed run, so it can only "
                        "be retried.",
                    )
                if rerun.resume is not None and rerun.resume.persona_id != ctx.run_persona_id:
                    raise RerunRefusedError(
                        "rerun_persona_changed",
                        "The persona this step now runs as is not the one that made its "
                        "tool calls, so it can only be retried.",
                    )
            if rerun is not None and not await consume_run_state(db, rerun.source_run_id):
                # Another Retry / Continue of the same
                # run started first — buttons live on the latest attempt only.
                raise RerunRefusedError(
                    "rerun_not_allowed", "This run was already retried or continued."
                )
            executed = await _run_reachable_subgraph(
                ctx, resolved_root, trigger_context, steps, edges, paths_by_step, executor
            )
        except BaseException as exc:
            # The failure the run dies of, for `_store_run_state`.
            ctx.record.failure = exc
            raise

    except OAuthConsentRequired as exc:
        # Rollback FIRST, before touching
        # anything else — an IntegrityError raised anywhere inside the run
        # (or an unanticipated one from the bookkeeping
        # delivery insert) can leave this transaction aborted, and every
        # subsequent statement on it raises PendingRollbackError until a
        # rollback happens. Rollback expires every object in the session
        # (this project's `expire_on_commit=False` governs commit() only —
        # rollback() always expires), so everything from here on reads
        # only the plain locals captured before the try block, and
        # `conversation` is explicitly refreshed before it's touched again.
        await db.rollback()
        await db.refresh(conversation)
        logger.info(
            "Automation %s (graph) paused: OAuthConsentRequired for server %r (user %s)",
            automation_id,
            exc.mcp_server_name,
            owner_id,
        )
        message = (
            f'⚠️ Automation "{display_name}" has been paused because '
            f'reconnecting the "{exc.mcp_server_name}" integration is required. '
            "Please reconnect the integration and re-enable the automation."
        )
        instance.status = AutomationStatus.PAUSED_RECONSENT
        instance.last_error = message
        # Belt-and-braces: the scheduler's claim
        # query already excludes any non-ACTIVE instance regardless of a
        # trigger step's own next_run_at (the claim query filters on
        # AutomationInstance.status == ACTIVE), so this alone is not what
        # makes a paused_reconsent automation stop ticking. But relying on
        # that as the SOLE mechanism leaves every trigger instance-step's
        # next_run_at stale — if status is ever flipped back to ACTIVE (e.g.
        # a future resume path) without recomputing each step's cursor, a
        # stale-but-past next_run_at would fire immediately. Explicitly
        # clearing every trigger instance-step's cursor here (mirrors the
        # old linear runner) removes that latent trap. Iterates the
        # pre-captured `trigger_step_pairs` (not a fresh `steps`/`.role`
        # read — both would be expired post-rollback); only SETS the
        # instance-step's attribute below (the blueprint step's own
        # next_run_at column no longer exists — migration 0094).
        for _trigger_step, trigger_inst_step in trigger_step_pairs:
            if trigger_inst_step is not None:
                trigger_inst_step.next_run_at = None
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.PAUSED_RECONSENT,
            error=message,
            token_usage=_run_usage_or_none(ctx),
        )
        await db.commit()
        await _deliver_message(db, conversation, message, automation_run_id=automation_run_id)
        await _deliver_run_failure_message(
            db,
            automation_id=automation_id,
            owner_id=owner_id,
            display_name=display_name,
            delivery_chat_step_id=delivery_chat_step_id,
            automation_run_id=automation_run_id,
            message=message,
        )
        return

    except _UnattendedRunNeedsAttention as exc:
        # See the OAuthConsentRequired branch
        # above for the full "rollback first, locals only" rationale.
        await db.rollback()
        await db.refresh(conversation)
        logger.warning(
            "Automation %s (graph) marked error: unattended run hit %s (user %s)",
            automation_id,
            exc.reason,
            owner_id,
        )
        if exc.reason == "policy_blocked":
            message = (
                f'⚠️ Automation "{display_name}" could not complete because '
                "the request was blocked by chat policy. It has been marked as "
                "needing attention — review the automation's configuration, then "
                're-run it (or click "Run now") once fixed.'
            )
            run_status = AutomationRunStatus.POLICY_BLOCKED
        else:
            message = (
                f'⚠️ Automation "{display_name}" could not complete because '
                f'it needed clarification: "{exc.clarification_request}". Unattended '
                "automations can't answer follow-up questions, so it has been marked "
                "as needing attention — update the automation to remove the "
                'ambiguity, then re-run it (or click "Run now") once fixed.'
            )
            run_status = AutomationRunStatus.CLARIFICATION
        instance.status = AutomationStatus.ERROR
        instance.last_error = message
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=run_status,
            error=message,
            token_usage=_run_usage_or_none(ctx),
        )
        await db.commit()
        await _deliver_message(db, conversation, message, automation_run_id=automation_run_id)
        await _deliver_run_failure_message(
            db,
            automation_id=automation_id,
            owner_id=owner_id,
            display_name=display_name,
            delivery_chat_step_id=delivery_chat_step_id,
            automation_run_id=automation_run_id,
            message=message,
        )
        return

    except AutonomyCeilingError as exc:
        # See the OAuthConsentRequired branch
        # above for the full "rollback first, locals only" rationale.
        await db.rollback()
        await db.refresh(conversation)
        logger.warning(
            "Automation %s (graph) AutonomyCeilingError (ceiling=%r): %s",
            automation_id,
            ceiling,
            exc,
        )
        message = (
            f'⚠️ Automation "{display_name}" could not complete a step '
            "because it would require write access that this automation is not "
            "permitted to use. The automation remains active. "
            "Contact your administrator if you need write access enabled."
        )
        instance.last_error = message
        instance.last_run_at = datetime.now(UTC)
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.AUTONOMY_DENIED,
            error=message,
            token_usage=_run_usage_or_none(ctx),
        )
        await db.commit()
        await _deliver_message(db, conversation, message, automation_run_id=automation_run_id)
        await _deliver_run_failure_message(
            db,
            automation_id=automation_id,
            owner_id=owner_id,
            display_name=display_name,
            delivery_chat_step_id=delivery_chat_step_id,
            automation_run_id=automation_run_id,
            message=message,
        )
        return

    except RBACDeniedError as exc:
        # The pinned-skill persona gate in
        # ai_step_dispatch.py::run_library_skill_step (or a per-call
        # check_access denial inside its tool loop, incl. the
        # ProfileDeniedError subclass; or, the
        # BlueprintNotOfferedError subclass run_graph raises itself before
        # any step when no connected persona offers the owner this admin
        # blueprint any more). Deliberately its own
        # branch, not a fall-through to the generic except Exception below:
        # without one, a real RBAC denial was reported to the owner as
        # AUTOMATION_GENERIC_ERROR_MESSAGE ("unexpected error... contact
        # your administrator"), which names nothing either party can act
        # on. Two differences from the AutonomyCeilingError branch just
        # above, both deliberate: (1) status='error', not "stays active" —
        # a ceiling denial can be transient across a branching graph, but a
        # missing persona connection (or a profile denial) on a PINNED
        # skill will not self-heal, so leaving
        # the automation active just reschedules the identical denial
        # forever (the same "needs a human to fix the config" reasoning as
        # the clarification/policy-block branch above); (2) the message
        # names the skill via exc.skill_display_name — set only by the
        # pinned-skill raise site, unlike a chat-turn RBACDeniedError, whose message is
        # audit-trail-only and never shown to the user (skill-name-probing
        # concern — does not apply here: the owner already picked the
        # block naming this skill from an admin-curated library).
        #
        # See the OAuthConsentRequired branch
        # above for the full "rollback first, locals only" rationale.
        await db.rollback()
        await db.refresh(conversation)
        logger.warning(
            "Automation %s (graph) RBACDeniedError: %s",
            automation_id,
            exc,
        )
        # Only quote skill_label when it's a REAL
        # name — the unset fallback used to render as `access to 'a skill'`,
        # which quotes a placeholder phrase as though it were the skill's
        # actual name. The unset case is live, not theoretical: the
        # per-call check_access denial inside the tool loop
        # (groups/base.py, PersonaSubagent._execute_skill_call) raises this
        # same exception class without skill_display_name and reaches this
        # branch too.
        skill_label = (
            repr(exc.skill_display_name)
            if exc.skill_display_name
            else "a skill this automation uses"
        )
        # Name the consequence too, not just the
        # remedy. `status = AutomationStatus.ERROR` two lines below means
        # the scheduler will NOT retry this automation on its own — it sits
        # idle until an admin fixes the access (a persona connection, or
        # the security profile) AND the owner explicitly resumes it (there
        # is no auto-recovery once an automation lands in `error`). Leaving
        # that unstated read as if restoring access alone were enough,
        # which it isn't.
        # Access is persona connections — the
        # remedy is a connection to a persona that offers the skill.
        if isinstance(exc, PersonaDoesNotOfferSkillError):
            # The blueprint runs as the persona
            # the owner reaches it through, and that persona does not offer
            # a step's skill — the remedy is the admin's (attach the skill to
            # the persona); the log line above carries the refusal reason.
            # Names the persona, never the skill — the employee-facing
            # redaction rule. The exception message (in the log line above)
            # keeps the skill for an admin; a run-start refusal writes no
            # trace row — only the step-time backstop
            # (`run_library_skill_step`) records one, with the skill id.
            message = (
                f'⚠️ Automation "{display_name}" could not run because the '
                f"persona {exc.persona_display_name!r} it runs as does not offer "
                f"one of the skills its steps use — ask your administrator to "
                f"add it to that persona, then resume this automation."
            )
        elif isinstance(exc, AutomationPersonaUnreachableError):
            # The persona this own automation belongs
            # to is one its owner no longer reaches. Kept, dormant; names the
            # persona only, never a skill.
            message = (
                f'⚠️ Automation "{display_name}" could not run because you can\'t reach '
                f"the persona {exc.persona_display_name!r} right now — ask your "
                f"administrator to connect you to it (or enable it), then resume "
                f"this automation."
            )
        elif isinstance(exc, AutomationBrokenStepError):
            # A personal-skill step lost its skill.
            message = (
                f'⚠️ Automation "{display_name}" could not run because a skill one of '
                f"its steps uses was deleted — replace or remove that step, then "
                f"resume this automation."
            )
        elif isinstance(exc, PersonalSkillDormantError):
            # The owner's own automation pins a
            # personal skill whose home persona they no longer reach
            # (disconnected or disabled). The skill is kept and returns when
            # they reconnect; the message names the persona only.
            message = (
                f'⚠️ Automation "{display_name}" could not run because a skill it uses '
                f"was taught on the persona {exc.persona_display_name!r}, which you "
                f"can't reach right now — ask your administrator to connect you to it "
                f"(or enable it), then resume this automation."
            )
        elif isinstance(exc, PersonaToolNotAttachedError):
            # A tool the run persona attached was
            # detached (or the persona left the owner) mid-run. Names the
            # persona — never the tool (admin-tier) nor a skill.
            message = (
                f'⚠️ Automation "{display_name}" could not complete because the '
                f"persona {exc.persona_display_name!r} it runs as no longer offers "
                f"a tool this automation uses — ask your administrator, then "
                f"resume this automation."
            )
        elif isinstance(exc, NoRunPersonaError):
            # A free_prompt step of the owner's
            # own automation runs as one of their personas, and they reach
            # none — the remedy is a persona connection, no skill involved.
            message = (
                f'⚠️ Automation "{display_name}" could not run because you are '
                f"not connected to any persona it could run as — ask your "
                f"administrator to connect you to a persona, then resume this "
                f"automation."
            )
        elif isinstance(exc, BlueprintNotOfferedError):
            # The persona rule, not a skill — same wording
            # style and the same remedy shape as the pinned-skill denial.
            message = (
                f'⚠️ Automation "{display_name}" could not run because none of '
                f"your personas offers this automation any more — ask your "
                f"administrator to connect you to a persona that offers it, then "
                f"resume this automation."
            )
        elif isinstance(exc, ProfileDeniedError):
            # The owner's own security profile
            # refused one of the skill's tools (the tool is never named; a
            # profile has no skill list since migration 0109). The remedy is
            # the profile, not a persona.
            message = (
                f'⚠️ Automation "{display_name}" could not complete because '
                f"your security profile ({exc.profile_name!r}) does not allow "
                f"{skill_label} — ask your administrator to review your "
                f"security profile, then resume this automation."
            )
        else:
            message = (
                f'⚠️ Automation "{display_name}" could not complete because '
                f"none of your personas offers {skill_label} — ask your "
                f"administrator to connect you to a persona that offers it, then "
                f"resume this automation."
            )
        instance.status = AutomationStatus.ERROR
        instance.last_error = message
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.RBAC_DENIED,
            error=message,
            token_usage=_run_usage_or_none(ctx),
        )
        await db.commit()
        await _deliver_message(db, conversation, message, automation_run_id=automation_run_id)
        await _deliver_run_failure_message(
            db,
            automation_id=automation_id,
            owner_id=owner_id,
            display_name=display_name,
            delivery_chat_step_id=delivery_chat_step_id,
            automation_run_id=automation_run_id,
            message=message,
        )
        return

    except SkillUnavailableError as exc:
        # The `enabled`-axis gate in
        # ai_step_dispatch.py::run_library_skill_step, modeled directly on
        # the RBACDeniedError branch just above (same shape: deliberately
        # its own branch, not a fall-through to the generic except
        # Exception below, so the owner sees a message naming the skill and
        # the remedy instead of AUTOMATION_GENERIC_ERROR_MESSAGE). Same
        # status='error' reasoning too: a disabled skill/persona will not
        # self-heal on the next tick any more than a missing persona
        # connection would — leaving the automation active would only
        # reschedule the identical denial forever. Distinct wording from
        # the RBAC branch ("has been disabled by an administrator", not
        # "none of your personas offers") because the remedy is different —
        # re-enabling the skill/persona, not connecting the owner to a
        # persona — and, unlike an RBAC denial, this fires for every user
        # connected to that persona, not this owner's access specifically.
        #
        # See the OAuthConsentRequired branch
        # above for the full "rollback first, locals only" rationale.
        await db.rollback()
        await db.refresh(conversation)
        logger.warning(
            "Automation %s (graph) SkillUnavailableError: %s",
            automation_id,
            exc,
        )
        # Always set at both SkillUnavailableError raise sites in
        # run_library_skill_step (unlike RBACDeniedError, which has an
        # unnamed raise site inside the per-call tool loop) — the `else`
        # branch is defensive-only, mirroring the RBAC branch's own
        # fallback shape rather than assuming that invariant holds forever.
        skill_label = (
            repr(exc.skill_display_name)
            if exc.skill_display_name
            else "a skill this automation uses"
        )
        # Which axis fired (`exc.reason`) drives which
        # of two DIFFERENT messages is shown — collapsing both into one
        # generic "has been disabled" sentence, naming only the skill, sent
        # an admin who opened that (perfectly enabled) skill's settings
        # with nothing to act on whenever it was the PERSONA (then: the
        # group), not the skill, that was actually disabled. `group_label`
        # (a legacy name; it holds the persona's name) mirrors `skill_label`'s
        # own real-name-vs-fallback shape — `exc.group_display_name` is set
        # at both raise sites in `run_library_skill_step` (unlike
        # `skill_display_name`, which has an unnamed raise site elsewhere),
        # so the fallback branch here is defensive-only, same as
        # `skill_label`'s.
        #
        # This used to read `exc.group_name` —
        # then the group's internal routing SLUG (never shown in any UI) —
        # so an owner saw something like "the skill group
        # 'ops-automation-internal'" instead of a human label. Now
        # both fields carry the offering persona's name (the attribute
        # names are legacy); `group_display_name` is the owner-facing one
        # quoted here, `group_name` stays audit-only
        # (`audit_tool_calls.skill_group` — a column name kept by design —
        # reads it via `runner.py::_execute_ai_step`, consistent with the
        # RBAC branch above). `persona_disabled` means every persona
        # through which the owner reaches the skill is disabled.
        group_label = (
            repr(exc.group_display_name) if exc.group_display_name else "a persona it uses"
        )
        if exc.reason == "persona_disabled":
            message = (
                f'⚠️ Automation "{display_name}" could not complete '
                f"because the persona {group_label} that offers "
                f"{skill_label} has been disabled by an administrator — ask "
                f"them to re-enable the persona, then resume this "
                f"automation."
            )
        else:
            message = (
                f'⚠️ Automation "{display_name}" could not complete because '
                f"this automation uses a skill that has been disabled by an "
                f"administrator ({skill_label}) — contact your administrator to "
                f"re-enable it, then resume this automation."
            )
        instance.status = AutomationStatus.ERROR
        instance.last_error = message
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.ERROR,
            error=message,
            token_usage=_run_usage_or_none(ctx),
        )
        await db.commit()
        await _deliver_message(db, conversation, message, automation_run_id=automation_run_id)
        await _deliver_run_failure_message(
            db,
            automation_id=automation_id,
            owner_id=owner_id,
            display_name=display_name,
            delivery_chat_step_id=delivery_chat_step_id,
            automation_run_id=automation_run_id,
            message=message,
        )
        return

    except UndeclaredToolError as exc:
        # Mirrors AutonomyCeilingError
        # immediately above: both are a per-call safety-chokepoint denial,
        # not a run-level failure. Previously this fell through to the
        # generic `except Exception` below (`status='error'`, a permanent
        # disable until an admin re-enables it) even though the underlying
        # cause — an admin narrowed the skill's declared tool set — is
        # exactly the kind of thing that may get fixed without disabling
        # the automation itself.
        #
        # See the OAuthConsentRequired branch
        # above for the full "rollback first, locals only" rationale.
        await db.rollback()
        await db.refresh(conversation)
        logger.warning(
            "Automation %s (graph) UndeclaredToolError: %s",
            automation_id,
            exc,
        )
        message = (
            f'⚠️ Automation "{display_name}" could not complete a step '
            "because the tool it tried to use is no longer available for that "
            "skill. The automation remains active. Contact your administrator "
            "to review the skill's configuration."
        )
        instance.last_error = message
        instance.last_run_at = datetime.now(UTC)
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.ERROR,
            error=message,
            token_usage=_run_usage_or_none(ctx),
        )
        await db.commit()
        await _deliver_message(db, conversation, message, automation_run_id=automation_run_id)
        await _deliver_run_failure_message(
            db,
            automation_id=automation_id,
            owner_id=owner_id,
            display_name=display_name,
            delivery_chat_step_id=delivery_chat_step_id,
            automation_run_id=automation_run_id,
            message=message,
        )
        return

    except AutomationGraphUnsupportedError as exc:
        # A TOP-LEVEL for_each loop executes for real —
        # the only case reaching this branch now is a NESTED for_each.
        # `exc`'s message is entirely programmer-authored (our
        # own raise call, never user/exception-message data), so it's safe
        # to surface verbatim, unlike the sanitized-only branches below.
        #
        # See the OAuthConsentRequired branch
        # above for the full "rollback first, locals only" rationale.
        await db.rollback()
        await db.refresh(conversation)
        logger.warning(
            "Automation %s (graph) unsupported: %s",
            automation_id,
            exc,
        )
        message = f'⚠️ Automation "{display_name}" could not run: {exc} Contact your administrator.'
        instance.status = AutomationStatus.ERROR
        instance.last_error = message
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.ERROR,
            error=message,
            token_usage=_run_usage_or_none(ctx),
        )
        await db.commit()
        await _deliver_message(db, conversation, message, automation_run_id=automation_run_id)
        await _deliver_run_failure_message(
            db,
            automation_id=automation_id,
            owner_id=owner_id,
            display_name=display_name,
            delivery_chat_step_id=delivery_chat_step_id,
            automation_run_id=automation_run_id,
            message=message,
        )
        return

    except AutomationLoopListRefError as exc:
        # A for_each step's list_ref did not
        # resolve to a list. Only the resolved TYPE is ever surfaced (never
        # the value — it may be large or sensitive).
        #
        # See the OAuthConsentRequired branch
        # above for the full "rollback first, locals only" rationale.
        await db.rollback()
        await db.refresh(conversation)
        logger.warning(
            "Automation %s (graph) for_each step %s: list_ref resolved to a %s, not a list",
            automation_id,
            exc.step_id,
            exc.resolved_type,
        )
        message = (
            f'⚠️ Automation "{display_name}" could not run because a loop '
            f"step's list reference did not resolve to a list (got {exc.resolved_type}). "
            "Contact your administrator."
        )
        instance.status = AutomationStatus.ERROR
        instance.last_error = message
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.ERROR,
            error=message,
            token_usage=_run_usage_or_none(ctx),
        )
        await db.commit()
        await _deliver_message(db, conversation, message, automation_run_id=automation_run_id)
        await _deliver_run_failure_message(
            db,
            automation_id=automation_id,
            owner_id=owner_id,
            display_name=display_name,
            delivery_chat_step_id=delivery_chat_step_id,
            automation_run_id=automation_run_id,
            message=message,
        )
        return

    except AutomationLoopAllIterationsFailedError as exc:
        # Every iteration of a for_each
        # loop failed. A single failing iteration is NOT this branch (it's
        # recorded as an error entry in the loop's own result list and the
        # run continues) — only a WHOLLY broken loop reaches here.
        #
        # See the OAuthConsentRequired branch
        # above for the full "rollback first, locals only" rationale.
        await db.rollback()
        await db.refresh(conversation)
        logger.warning(
            "Automation %s (graph) for_each step %s: all %d iteration(s) failed",
            automation_id,
            exc.step_id,
            exc.attempted,
        )
        message = (
            f'⚠️ Automation "{display_name}" could not complete because '
            "every item in one of its loop steps failed. Review the loop step's "
            'configuration, then re-run it (or click "Run now") once fixed.'
        )
        # Every iteration failed on a provider refusal — say so
        # (one WARNING with its cause; the owner gets the refusal's message).
        loop_refusal = _loop_refusal(exc)
        if loop_refusal is not None:
            log_model_refusal(
                logger,
                f"Automation {automation_id} (graph) for_each step {exc.step_id}",
                exc.causes[0],
                loop_refusal,
            )
            message = _refusal_owner_message(loop_refusal)
        instance.status = AutomationStatus.ERROR
        instance.last_error = message
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.ERROR,
            error=message,
            token_usage=_run_usage_or_none(ctx),
        )
        await db.commit()
        await _deliver_message(db, conversation, message, automation_run_id=automation_run_id)
        await _deliver_run_failure_message(
            db,
            automation_id=automation_id,
            owner_id=owner_id,
            display_name=display_name,
            delivery_chat_step_id=delivery_chat_step_id,
            automation_run_id=automation_run_id,
            message=message,
        )
        return

    except RerunRefusedError as exc:
        # A Continue that cannot start. Nothing ran; the
        # owner is told, the instance's own state is left alone.
        await db.rollback()
        await db.refresh(conversation)
        logger.warning("Automation %s rerun refused: %s", automation_id, exc)
        message = f'⚠️ Automation "{display_name}" could not continue the failed run: {exc.message}'
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.ERROR,
            error=message,
            token_usage=None,
        )
        await db.commit()
        await _deliver_message(db, conversation, message, automation_run_id=automation_run_id)
        await _deliver_run_failure_message(
            db,
            automation_id=automation_id,
            owner_id=owner_id,
            display_name=display_name,
            delivery_chat_step_id=delivery_chat_step_id,
            automation_run_id=automation_run_id,
            message=message,
        )
        return

    except LLMTransientError as exc:
        # See the OAuthConsentRequired branch
        # above for the full "rollback first, locals only" rationale. No
        # `_deliver_message` call on this branch, so `conversation` needs
        # no refresh.
        await db.rollback()
        logger.error(
            "Automation %s (graph) LLMTransientError (user %s): %s",
            automation_id,
            owner_id,
            exc,
            exc_info=True,
        )
        instance.status = AutomationStatus.ERROR
        instance.last_error = AUTOMATION_GENERIC_ERROR_MESSAGE
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.ERROR,
            error=AUTOMATION_GENERIC_ERROR_MESSAGE,
            token_usage=_run_usage_or_none(ctx),
        )
        await db.commit()
        # No monitoring-thread `_deliver_message` on this branch (see the
        # comment above) — but the owner still gets a per-run delivery
        # thread stating the (sanitized, generic) failure, same as every
        # other branch above.
        await _deliver_run_failure_message(
            db,
            automation_id=automation_id,
            owner_id=owner_id,
            display_name=display_name,
            delivery_chat_step_id=delivery_chat_step_id,
            automation_run_id=automation_run_id,
            message=AUTOMATION_GENERIC_ERROR_MESSAGE,
        )
        return

    except asyncio.CancelledError:
        # A worker (or the
        # `all`-mode lifespan) shutting down cancels this run deliberately
        # rather than leaving its `automation_runs` row `running` forever
        # for `reap_stale_automation_runs` to eventually notice (that
        # reaper stays the backstop for a HARD kill — SIGKILL, OOM — which
        # never reaches this handler at all). `CancelledError` is a
        # `BaseException`, not an `Exception` (Python 3.8+), so it reaches
        # HERE rather than the generic `except Exception` below — deliberate,
        # not an oversight: this branch's whole point is to run ON
        # cancellation, distinct from the "the run itself failed" ones.
        #
        # Rollback first (same "locals only" discipline as every branch
        # above — read nothing off `instance`/`automation` after this
        # point, only SET), close the run with the FIXED, distinct
        # cancellation message (see its own docstring in
        # `backend/constants.py` for why it's not
        # `AUTOMATION_GENERIC_ERROR_MESSAGE`), commit, then RE-RAISE —
        # never swallow a cancellation, or the task never actually stops
        # and the process's shutdown sequence hangs waiting for it.
        await db.rollback()
        logger.warning(
            "Automation %s (graph) run for instance %s cancelled — closing "
            "the run row as error rather than leaving it running",
            automation_id,
            instance_id,
        )
        instance.status = AutomationStatus.ERROR
        instance.last_error = AUTOMATION_CANCELLED_ERROR_MESSAGE
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.ERROR,
            error=AUTOMATION_CANCELLED_ERROR_MESSAGE,
            token_usage=_run_usage_or_none(ctx),
        )
        await db.commit()
        raise

    except Exception as exc:
        # (An example:
        # An IntegrityError from a poisoned bookkeeping insert —
        # lands HERE, the generic catch-all). See the OAuthConsentRequired
        # branch above for the full "rollback first, locals only"
        # rationale; no `_deliver_message` call on this branch, so
        # `conversation` needs no refresh.
        await db.rollback()
        # A permanent provider refusal (credits, card, key,
        # unknown model) is the account's problem, not an unexpected error —
        # one WARNING with the cause and no traceback, and a message that
        # says the model's provider refused (never the provider's own text).
        refusal = classify_model_refusal(exc)
        if refusal is None:
            logger.error(
                "Automation %s (graph) run failed (user %s): %s",
                automation_id,
                owner_id,
                exc,
                exc_info=True,
            )
            failure_message = AUTOMATION_GENERIC_ERROR_MESSAGE
            if isinstance(exc, (CredentialRefused, ServiceCredentialRejectedError)):
                failure_message = _credential_refused_owner_message(display_name, exc)
        else:
            log_model_refusal(
                logger, f"Automation {automation_id} (graph) run (user {owner_id})", exc, refusal
            )
            failure_message = _refusal_owner_message(refusal)
        instance.status = AutomationStatus.ERROR
        # Sanitized string ONLY — the real exception stays in the
        # logs above (two-tier error discipline, Part B). This
        # branch also catches ConditionEvaluationError (an unknown operator
        # or malformed operands) — a config problem, not a secret-bearing
        # exception, but treated the same: never surfaced verbatim.
        instance.last_error = failure_message
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.ERROR,
            error=failure_message,
            token_usage=_run_usage_or_none(ctx),
        )
        await db.commit()
        # Same reasoning as the LLMTransientError branch above — a per-run
        # delivery thread stating the sanitized generic failure, even
        # though this branch never touches the monitoring conversation.
        await _deliver_run_failure_message(
            db,
            automation_id=automation_id,
            owner_id=owner_id,
            display_name=display_name,
            delivery_chat_step_id=delivery_chat_step_id,
            automation_run_id=automation_run_id,
            message=failure_message,
        )
        return

    # --- success ------------------------------------------------------------------
    instance.last_run_at = datetime.now(UTC)
    # A step can change this instance from another session while
    # the run is going (an own-automation AI step deleting its own skill
    # pauses the automation: status 'error', a message naming the remedy).
    # The in-memory copy is stale (expire_on_commit=False), so healing it
    # below would write 'active' / no message over that pause. When the stored
    # status or message differs from what this run loaded, adopt the stored
    # values and leave them alone.
    stored = await get_instance_status_and_error(db, instance_id)
    changed_elsewhere = stored is not None and stored != (
        instance.status,
        instance.last_error,
    )
    if changed_elsewhere:
        await db.refresh(instance, ["status", "last_error"])
    elif executed > 0:
        # A zero-dispatch run leaves any pre-existing status/last_error
        # untouched — "nothing ran on this tick" (e.g. a "notify only when X"
        # condition evaluating false) must not read as "the automation is
        # healthy again" when a prior run actually failed for an unrelated
        # reason. See _run_reachable_subgraph's WARN for the full rationale.
        if instance.status == AutomationStatus.ERROR:
            instance.status = AutomationStatus.ACTIVE
        instance.last_error = None
    try:
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.SUCCESS,
            error=None,
            token_usage=_run_usage_or_none(ctx),
        )
        await db.commit()
    except Exception as exc:
        # The success path needs the
        # SAME rollback-then-upsert treatment as every except branch above.
        # The per-call savepoints (`_deliver_message`/
        # `_deliver_webhook`) close the two KNOWN routes by which a
        # swallowed DB error could reach here with the transaction already
        # aborted; this is belt-and-suspenders against any other — the
        # `close_automation_run`/`commit` pair above is exactly where a
        # poisoned transaction's `PendingRollbackError` (or a fresh error
        # from the upsert/commit itself) would otherwise escape uncaught,
        # leaving the run row stuck `running` forever. Rollback first (same
        # "locals only" discipline as the except branches above — read
        # nothing off `instance`/`automation` after this point, only SET),
        # then close the SAME run id as `error` via the same idempotent
        # upsert so the row and the instance/automation state agree.
        await db.rollback()
        logger.error(
            "Automation %s (graph) succeeded but closing the run failed (user %s): %s",
            automation_id,
            owner_id,
            exc,
            exc_info=True,
        )
        instance.status = AutomationStatus.ERROR
        instance.last_error = AUTOMATION_GENERIC_ERROR_MESSAGE
        await close_automation_run(
            db,
            automation_run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.ERROR,
            error=AUTOMATION_GENERIC_ERROR_MESSAGE,
            token_usage=_run_usage_or_none(ctx),
        )
        await db.commit()
        return

    elapsed_ms = int((time.monotonic() - start) * 1000)
    logger.info(
        "Automation %s (graph) completed successfully in %d ms, %d step(s) dispatched (user %s)",
        automation.id,
        elapsed_ms,
        executed,
        owner_id,
    )
