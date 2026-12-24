"""ai_step Source dispatch — free_prompt | library_skill.

An ``action/ai_step`` block used to have exactly one behaviour-bearing
field (``config.prompt_template``), rendered and handed straight to
``Supervisor.run`` — a free prompt WITH full routing and tool access. Under
the persona model, an ai_step is one of exactly two Source
modes, and BOTH run as a persona — "persona
P invokes skill S", the run shape an employee gets from ``/`` in chat — with
P's attached tools, under the autonomy ceiling, P's own model writing the
output:

  library_skill  — ``run_library_skill_step``. Persona P invokes exactly
                    ONE named skill (``source_skill_id``), bypassing the
                    Supervisor entirely: ``PersonaSubagent(P, skill)`` —
                    P's attached tools ∪ the skill's declared ones, P's
                    prompt plus the skill's instructions, the skill's model
                    override else P's.
  free_prompt    — ``run_free_prompt_step``. A persona turn with the step's
                    prompt: ``PersonaSubagent(P, None)`` — P's attached
                    tools, prompt and model.

**Which persona.** An admin blueprint's steps run as the persona through
which the owner reaches the blueprint (``persona_automations``, first in
picker order) — resolved once per run by ``run_graph``, which also refuses
the run up front when that persona does not offer a step's skill
(``PersonaDoesNotOfferSkillError``), and passed in as ``persona_id``. An
employee's OWN automation has no persona link, so ``persona_id`` is
``None`` and the step picks: a ``library_skill`` step runs as the owner's
FIRST connected, usable persona offering the skill (picker order — the pick
the pinned-skill gate always made), a ``free_prompt`` step as
their first connected, usable persona. Either way the owner is that
persona's connected user, so **the run never reaches more than the owner
could reach in chat** — the persona's tools are exactly what the owner's
own ``/``-invocation of the skill under that persona would offer — and the
owner's security profile, their own tool view and the read-only
ceiling narrow it further.

The gates, all BEFORE any model call so a denied run costs nothing, each
read fresh (column scalars — the scheduler's per-batch
session could otherwise hand back a stale ``enabled`` from its identity
map). Owner's own automation, ``library_skill``: (1)
``SkillUnavailableError(reason="persona_disabled")`` when the owner is
connected to a persona offering the skill but every one is disabled; (2)
``SkillUnavailableError(reason="skill_disabled")`` when the skill is; (3)
``RBACDeniedError`` when no connected persona offers it. Admin blueprint
(the run persona given): the same three, against THAT persona — (3) being
``PersonaDoesNotOfferSkillError`` (``check_persona_skill_dispatchable``), the
step-time backstop of ``run_graph``'s run-start check (a ``for_each`` body
runs much later). ``free_prompt`` with no persona to run as:
``NoRunPersonaError``. The security profile never refuses the step as such
(it restricts servers and tools only — migration 0109): its denials apply
per call. Every call goes through the chokepoint — ``check_access``
for a declared tool, ``check_tool_access`` for an attached one — and the
autonomy ceiling (``automation_ceiling_ctx``), which blocks a mutating
tool under ``read_only`` whichever way it was reached. **The governing
principle (verbatim, maintainer): an automation can never reach a capability
the user couldn't reach themselves in chat, and may reach less.**

The persona's own text is the step's output (``_persona_answer``): the
Supervisor's model never writes it. Only when the tool loop hits the run
persona's hard tool-call limit (the persona's soft limit is
ignored — there is nobody to ask) (no final text exists) is the partial result
summarised — ``synthesise_tool_calls``, on the PERSONA's model (the skill's
override when set), exactly as chat does. The Chat Policy guard screens the
prompt first, as on every path (its model: the ``guard`` list else the
``supervisor`` list — ``_require_supervisor_model`` survives for that alone).
A blueprint once opted into this run shape (``automations.
persona_tools``, migration 0116); the legacy path — the pinned skill's
declared tools only, its result synthesised on the Supervisor model, and a
tool-less ``free_prompt`` call on that model — is gone (migration 0118).

Every helper returns a ``SupervisorResult`` — NOT a new result type — so
``backend/automations/runner.py::_execute_ai_step``'s existing
classification/audit/delivery logic (which reads ``sup_result.response`` /
``.policy_blocked`` / ``.clarification_request`` / ``.usage`` / etc.) needs
no changes beyond calling one of these instead of ``Supervisor.run``.
``clarification_request`` stays permanently unreachable from either branch
(a persona run's tool loop has no clarify option) — that ``SupervisorResult``
field simply stays at its default (``None``). ``policy_blocked`` is
DIFFERENT: see the Chat Policy paragraph below —
both branches CAN now set it. The shared classification code in
``_execute_ai_step`` is written generically against the dataclass, not
against what THIS module happens to produce, so it needed no changes at
all to carry ``policy_blocked`` end to end once this module started
setting it — the receiver (``_execute_ai_step``'s classification +
``graph_runner.py``'s ``_UnattendedRunNeedsAttention`` branch) was already
intact and waiting; this module is what gives it a sender.

Chat Policy — screens the automation, not a subset of it (rewritten
a FIFTH time — this time by deleting the mechanism, not
extending it; the maintainer's decision, 2026-08-29)
---------------------------------------------------------------------------
Every ai_step's fully rendered prompt is screened by the Chat Policy guard
before the persona runs — the exact string ``run_free_prompt_step``/
``run_library_skill_step`` already receive as *prompt*, produced by
``runner.py::_render_prompt`` before either helper is ever called. That
includes the admin's own ``config.prompt_template`` text and every resolved
param value, whatever root it came from. There is no subset any more:
nothing about a substring's origin is examined before it reaches the guard.

**Four earlier attempts each computed a different proxy for "which part of
this text did the user write", and each proxy was wrong in a different,
reachable way. Read this before reaching for a fifth one.**

  1. **Whole-string exclusion.** Skip screening any param string that
     CONTAINS a ``{root.path}``-shaped token at all. Broke immediately:
     appending any reference-shaped suffix to a payload, even a fake one,
     evaded screening completely — the guard never saw the user's own
     words.
  2. **Per-token strip.** Remove only the matched token substrings before
     screening what's left. Broke two ways: an UNKNOWN root (one this
     automation's namespace never resolves at all, e.g. a fabricated
     ``{q.*}``) was stripped exactly like a real one, so the payload text
     *was* the token and vanished before screening; and the walker visited
     dict VALUES only, so payload text smuggled into a dict KEY reached the
     model completely unscreened.
  3. **Static graph provenance.** Defer a root's content only if
     ``variables.available_roots`` says this step could legally reference
     it — a compile-time, graph-ancestry fact. Broke because a RUN's real
     namespace is built INCREMENTALLY, only from steps that actually
     executed, and the two disagree in concrete, reachable shapes: a step
     in a PRUNED condition branch that is still a static ancestor of a
     fan-in target; a ``for_each`` BODY step referencing the LOOP STEP'S
     OWN ``output_key``, unwritten until every iteration finishes; a
     MULTI-TRIGGER graph, where the static view spans every trigger's
     subgraph but only one fires per run. In all three the static analysis
     said "available" (defer it) while the real run never populated it, so
     the guard's own "unknown root: leave literal" fallback let the raw
     token text — the payload — straight through.
  4. **Live namespace provenance.** Build the screening namespace from the
     run's ACTUAL, incrementally-built namespace instead of a static model
     of it — the mechanism attempt 3 was missing, and it closed every
     bypass attempt 3 had. It still had one: ``graph_runner.py`` itself
     writes the user's OWN stored step params verbatim into the live
     namespace under several roots that are not "trigger" — the trigger
     step's own ``output_key`` alias, ``each`` (a ``for_each`` item drawn
     from the user's trigger params), a condition step's ``output_key``
     (whose result dict echoes its own ``left``/``right`` params back), and
     a second trigger step's params in a multi-trigger graph. Every one of
     those roots was "present in the live namespace", so the guard blanked
     it as deferred — and every one of them was the user's own text,
     resolved at runtime, never screened.

**The fix (attempt five): stop subsetting.** The unit of authorship is the
automation, not the field. ``automations.user_id`` is the only ownership
column on the table, ``POST /api/automations`` is the sole user-scoped
creation endpoint, there is no admin automations router, and the
blueprint/instance split that would let an admin author part of an
automation is future work. So for the code that exists
today, the topic policy applies to the WHOLE automation — every step,
including the block's own admin-authored template — not a computed subset
of it. Every earlier attempt tried to answer "which part of this string did
the user write" by inference — string shape, static graph ancestry, the
live incremental namespace — and inference from any of those signals can
always be wrong, because none of them is actually provenance: a
already-rendered prompt string carries no origin tag, and neither does the
live namespace it was built from. There is no sixth proxy to reach for;
the fix is to stop needing one. This is also why the fix REMOVES code
rather than adding it — there
is no longer a subset to compute, so there is nothing left to compute
wrongly.

**Why screening the admin's own template text is correct, not a
compromise.** Chat Policy is per-user (the owner's security profile's
override, else the workspace default): the SAME block is
permitted for an owner whose policy's whitelist covers the topic and
refused for one whose blacklist forbids it — that per-policy difference is
the behaviour an admin building a shared block library actually wants. Exempting admin-authored
text from screening is exactly what requires distinguishing sources inside
one already-rendered prompt, and that distinguishing mechanism is the one
that failed five times running. A block that is off-policy for an owner now
fails LOUDLY, at run time, surfaced in the automation's own monitoring
conversation where the owner (or an admin reviewing the block) can see and
fix it — rather than silently, which is what every "admin text is exempt"
version produced for a genuine content problem sitting in a shared block.

**What was deleted, and why nothing replaces it.** ``build_screening_namespace``,
``_param_text_for_screening``, ``_iter_string_leaves``, the
``runtime_namespace``/``external_trigger_keys`` parameters threaded through
``_execute_ai_step``/``run_free_prompt_step``/``run_library_skill_step``,
and ``GraphRunContext.current_namespace`` (``backend/automations/graph_runner.py`` —
it existed for no consumer but this guard) are gone. ``variables.available_roots``
is UNCHANGED — the graph validator (``validate_automation_references``) still
uses it for its own, unrelated job of flagging an unwired/forward reference
at compose time; that job never needed provenance for a *security* decision,
only for a *linting* one, and was never part of the bypass history above.

Wiring is otherwise unchanged from every earlier revision, and still
mirrors ``Supervisor.run``'s own pre-flight (``supervisor.py:270-310``)
rather than inventing a second mechanism: ``resolve_effective_policy``
(``None`` → policy disabled or both lists blank → skip entirely, the SAME
zero-cost short-circuit chat gets), the guard-model resolution
(the ``guard`` list else the ``supervisor`` list, with the same
``ModelNotFoundError``/``ModelUnavailableError`` → warn-and-fall-back), and
``run_policy_guard`` itself, called on BOTH dispatch branches — the fully
rendered prompt reaches the guard either way. **Fail-open**, identical to
chat: any exception from the guard call is a WARN and the run proceeds;
RBAC and the autonomy ceiling are the hard boundaries here, this is not
one. See ``_screen_prompt_or_none``.

**The governing principle (verbatim, maintainer): an automation can never
reach a capability the user couldn't reach themselves in chat, and may
reach less.**

Neither helper here is reached at all for a block with an empty
``config.prompt_template`` (e.g. a pre-migration-0084 row a reseed cannot
repair, per that migration's docstring) — ``graph_runner.py``'s
``_default_step_executor`` raises before ever rendering a prompt or
calling either helper. A block that DOES reach dispatch with a non-empty
template but ``source=NULL`` is caught here, in ``_execute_ai_step``
(``backend/automations/runner.py``), which raises ``ValueError`` naming
the block — see that function for the branch. Both are loud failures into
``run_graph``'s existing ``status='error'`` path, never a silent skip.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from uuid import UUID

from backend.agents.backups import resolve_system_models
from backend.agents.chat_policy import resolve_effective_policy, resolve_guard, run_policy_guard
from backend.agents.exceptions import (
    NoRunPersonaError,
    PersonaDoesNotOfferSkillError,
    PersonalSkillDormantError,
    RBACDeniedError,
    SkillUnavailableError,
)
from backend.agents.llm import _aggregate_usage
from backend.agents.resume import ResumeState, turn_gathered
from backend.agents.supervisor import SupervisorResult, synthesise_tool_calls
from backend.db.constants import SystemModelSetting, TraceEventType
from backend.providers.registry import resolve_model
from backend.rbac.enforce import check_persona_skill_dispatchable
from backend.services import _automation_ai_step
from backend.telemetry.writer import write_trace_event

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


logger = logging.getLogger(__name__)


async def _require_supervisor_model(db: AsyncSession) -> None:
    """Refuse when no ``supervisor`` model list is configured — the Chat
    Policy guard's last fallback (``_screen_prompt_or_none``). Never the
    step's output model: a persona writes that. The list
    is resolved here only to prove it is set and usable; the guard resolves
    it again with its backups (``resolve_guard``).

    Raises ``ValueError`` if the supervisor model isn't configured (the
    caller's existing try/finally in ``_execute_ai_step`` turns this into an
    ``AuditStatus.ERROR`` row).
    """
    if (
        await resolve_system_models(db, SystemModelSetting.SUPERVISOR, resolve=resolve_model)
        is None
    ):
        raise ValueError("Supervisor model is not configured in system_config")


async def _screen_prompt_or_none(
    db: AsyncSession,
    *,
    owner_id: UUID,
    audit_event_id: UUID,
    prompt: str,
    seq_ref: list[int],
    usage_acc: list[dict],
) -> SupervisorResult | None:
    """Chat-Policy pre-flight over an ai_step's fully rendered *prompt*
    (deleted-not-extended in the fifth rebuild — see the
    module docstring's "Chat Policy" section for the full history and why
    *prompt* — the WHOLE rendered string, admin template included — is the
    right thing to screen). Mirrors ``Supervisor.run``'s own pre-flight.

    Returns a ready-made ``policy_blocked=True`` ``SupervisorResult`` when
    the guard blocks the run; returns ``None`` in every other case (nothing
    to screen, policy disabled, guard allowed it, or the guard itself
    failed — fail-open) so the caller proceeds with its normal dispatch.
    The supervisor model (the guard's fallback) is resolved only once a
    policy is in effect, so "policy disabled" costs no model resolution.
    """
    if not prompt or not prompt.strip():
        return None

    effective_policy = await resolve_effective_policy(owner_id, db)
    if effective_policy is None:
        return None

    # Raises when the Supervisor model is unset (the step errors, as
    # before); the guard order itself — guard model, else the Supervisor
    # model — and each model's backups are
    # `resolve_guard`'s, with no persona model for an automation step.
    await _require_supervisor_model(db)
    guard_model, guard_backups = await resolve_guard(db, None, resolve=resolve_model)
    if guard_model is None:
        logger.warning("No guard model resolvable for ai_step dispatch — proceeding (fail-open)")
        return None

    try:
        verdict = await run_policy_guard(
            prompt,
            effective_policy,
            guard_model,
            audit_event_id=audit_event_id,
            seq=seq_ref,
            usage_out=usage_acc,
            actor="automation",
            backups=guard_backups,
        )
    except Exception:
        logger.warning(
            "Chat-policy guard failed for automation owner %s — proceeding as allowed (fail-open)",
            owner_id,
            exc_info=True,
        )
        return None

    if verdict.allowed:
        return None

    write_trace_event(
        audit_event_id,
        seq_ref[0],
        TraceEventType.POLICY_BLOCKED,
        "automation",
        {"reason": verdict.reason},
    )
    seq_ref[0] += 1
    return SupervisorResult(
        response=effective_policy.refusal_message,
        usage=_aggregate_usage(usage_acc),
        policy_blocked=True,
    )


async def _persona_answer(
    db: AsyncSession,
    *,
    persona_id: UUID,
    skill_id: UUID | None,
    subagent_result: Any,
    prompt: str,
    audit_event_id: UUID,
    seq_ref: list[int],
    usage_acc: list[dict],
    detail_level: str | None = None,
) -> str:
    """The step's output: the persona's own text — its direct
    answer, or its final text after the tool loop. Only when the loop was
    stopped at the run persona's hard tool-call limit (an
    automation has no soft-limit pause: nobody to ask) (no final text
    exists) is the
    partial result summarised — ``synthesise_tool_calls`` on the PERSONA's
    model (the skill's override when set), never the Supervisor's, exactly
    as chat does (``Supervisor.run``'s step-limit summary)."""
    answer = subagent_result.direct_answer or subagent_result.final_text
    if answer is not None:
        return answer
    from backend.agents.groups.base import resolve_persona_skill_models

    write_trace_event(
        audit_event_id,
        seq_ref[0],
        TraceEventType.STEP_LIMIT_REACHED,
        "automation",
        {"completed_calls": len(subagent_result.calls), "cap": subagent_result.tool_call_limit},
    )
    seq_ref[0] += 1
    persona = await _automation_ai_step.get_persona(db, persona_id)
    if persona is None:
        raise ValueError(f"Run persona {persona_id} no longer exists")
    skill = await _automation_ai_step.get_skill_by_id(db, skill_id) if skill_id else None
    model, backups, _model_id = await resolve_persona_skill_models(db, persona, skill)
    return await synthesise_tool_calls(
        model,
        prompt,
        subagent_result.calls,
        failed_calls=subagent_result.failed_calls,
        stopped_early=True,
        message_history=[],
        audit_event_id=audit_event_id,
        seq=seq_ref,
        backups=backups,
        usage_out=usage_acc,
        actor="automation",
        detail_level=detail_level,
    )


async def _pick_skill_persona(
    db: AsyncSession, *, owner_id: UUID, audit_event_id: UUID, skill: Any
) -> tuple[UUID, str]:
    """The persona a ``library_skill`` step of the owner's OWN automation
    runs as: the first of their connected, usable personas offering the
    skill, in picker order — refusing first (module docstring, gates 1-3).
    Each refusal writes its trace row at seq 0 (the first event this step
    writes) so it shows AS a denial in Audit Logs."""
    offering = await _automation_ai_step.connected_personas_offering_skill(db, owner_id, skill.id)
    enabled_offering = [row for row in offering if row.enabled]

    if not enabled_offering and skill.owner_user_id == owner_id:
        # The owner's own PERSONAL skill is dormant —
        # they are disconnected from its home persona, or it is disabled.
        # Refused before any model call, naming the persona only.
        home = await _automation_ai_step.get_persona(db, skill.owner_persona_id)
        write_trace_event(
            audit_event_id,
            0,
            TraceEventType.RBAC_DENIED,
            "automation",
            {"skill_id": str(skill.id)},
        )
        raise PersonalSkillDormantError(
            f"Personal skill {skill.name!r} of user {owner_id} is dormant: its home persona "
            f"{home.name if home else skill.owner_persona_id!r} is not reachable",
            persona_display_name=home.name if home else "its persona",
        )

    if offering and not enabled_offering:
        # Availability, not access: the owner is connected to a persona that
        # offers the skill, but every such persona is disabled.
        write_trace_event(
            audit_event_id,
            0,
            TraceEventType.SKILL_UNAVAILABLE,
            "automation",
            {"persona_id": str(offering[0].id)},
        )
        raise SkillUnavailableError(
            f"Every persona offering pinned skill {skill.name!r} to user {owner_id} is disabled",
            reason="persona_disabled",
            skill_display_name=skill.display_name,
            group_name=offering[0].name,
            group_display_name=offering[0].name,
            skill_name=skill.name,
        )

    if await _automation_ai_step.get_skill_enabled(db, skill.id) is not True:
        write_trace_event(
            audit_event_id,
            0,
            TraceEventType.SKILL_UNAVAILABLE,
            "automation",
            {"skill_id": str(skill.id)},
        )
        raise SkillUnavailableError(
            f"Skill {skill.id} ({skill.name!r}) is disabled",
            reason="skill_disabled",
            skill_display_name=skill.display_name,
            group_name=enabled_offering[0].name if enabled_offering else None,
            group_display_name=enabled_offering[0].name if enabled_offering else None,
            skill_name=skill.name,
        )

    if not enabled_offering:
        # The persona gate — the persona half of the `check_access` the
        # chokepoint applies before every tool call (RBAC_DENIED is
        # written before raising).
        write_trace_event(
            audit_event_id,
            0,
            TraceEventType.RBAC_DENIED,
            "automation",
            {"skill_id": str(skill.id)},
        )
        raise RBACDeniedError(
            f"None of user {owner_id}'s connected personas offers pinned skill {skill.name!r}",
            skill_display_name=skill.display_name,
            skill_name=skill.name,
        )
    return enabled_offering[0].id, enabled_offering[0].name


async def _check_run_persona(
    db: AsyncSession, *, owner_id: UUID, audit_event_id: UUID, persona_id: UUID, skill: Any
) -> str:
    """The step-time gates for an admin blueprint's run persona (resolved
    by ``run_graph``) invoking *skill* — the persona disabled since the run
    started, the skill disabled, or the pair no longer holding
    (``check_persona_skill_dispatchable`` → ``PersonaDoesNotOfferSkillError``).
    Returns the persona's name."""
    persona = await _automation_ai_step.get_persona(db, persona_id)
    persona_name = persona.name if persona is not None else str(persona_id)

    if await _automation_ai_step.get_persona_enabled(db, persona_id) is False:
        write_trace_event(
            audit_event_id,
            0,
            TraceEventType.SKILL_UNAVAILABLE,
            "automation",
            {"persona_id": str(persona_id)},
        )
        raise SkillUnavailableError(
            f"Run persona {persona_name!r} of pinned skill {skill.name!r} is disabled",
            reason="persona_disabled",
            skill_display_name=skill.display_name,
            group_name=persona_name,
            group_display_name=persona_name,
            skill_name=skill.name,
        )

    if await _automation_ai_step.get_skill_enabled(db, skill.id) is not True:
        write_trace_event(
            audit_event_id,
            0,
            TraceEventType.SKILL_UNAVAILABLE,
            "automation",
            {"skill_id": str(skill.id)},
        )
        raise SkillUnavailableError(
            f"Skill {skill.id} ({skill.name!r}) is disabled",
            reason="skill_disabled",
            skill_display_name=skill.display_name,
            group_name=persona_name,
            group_display_name=persona_name,
            skill_name=skill.name,
        )

    if not await check_persona_skill_dispatchable(owner_id, persona_id, skill.id, db):
        write_trace_event(
            audit_event_id,
            0,
            TraceEventType.RBAC_DENIED,
            "automation",
            {
                "skill_id": str(skill.id),
                "persona_id": str(persona_id),
                "reason": PersonaDoesNotOfferSkillError.reason,
            },
        )
        raise PersonaDoesNotOfferSkillError(
            f"{PersonaDoesNotOfferSkillError.reason}: persona {persona_name!r} (user "
            f"{owner_id}'s run persona) does not offer pinned skill {skill.name!r}",
            persona_display_name=persona_name,
            skill_display_name=skill.display_name,
            persona_name=persona_name,
            skill_name=skill.name,
        )
    return persona_name


def _usable_resume(
    resume: ResumeState | None, persona_id: UUID, skill_id: UUID | None
) -> ResumeState | None:
    """The stored calls of a Continue, when the step runs as the persona and
    skill that made them; the run's gathered-calls record learns
    which persona and skill it is. A different persona (the owner's picker
    changed since) cannot carry on another's calls: the step starts afresh —
    finished steps are still kept."""
    record = turn_gathered.get()
    if record is not None:
        record.persona_id = persona_id
        record.skill_id = skill_id
    if resume is None:
        return None
    if resume.persona_id != persona_id or resume.skill_id != skill_id:
        logger.warning(
            "Continue: step now runs as persona %s / skill %s, not the %s / %s that made "
            "its stored calls — starting the step afresh",
            persona_id,
            skill_id,
            resume.persona_id,
            resume.skill_id,
        )
        return None
    return resume


async def run_library_skill_step(
    db: AsyncSession,
    *,
    owner_id: UUID,
    audit_event_id: UUID,
    persona_id: UUID | None,
    skill_id: UUID,
    prompt: str,
    resume: ResumeState | None = None,
) -> SupervisorResult:
    """Run a ``library_skill`` ai_step: persona P invokes skill *skill_id*.

    *persona_id* — P for an admin blueprint (``run_graph``'s pick, checked
    here again by ``_check_run_persona``); ``None`` for the owner's own
    automation, whose P is their first connected, usable persona offering
    the skill (``_pick_skill_persona``). Both gate before any model call
    (module docstring). Then the Chat Policy guard screens *prompt*, and
    ``PersonaSubagent(P, skill)`` runs: P's attached tools ∪ the skill's
    declared ones (minus profile denials and the owner's own tool-view
    gaps), P's prompt plus the skill's instructions, the skill's model
    override else P's — never more than the owner could reach by invoking
    the skill under P in chat. P's own text is the output
    (``_persona_answer``).

    Raises ``ValueError`` if ``skill_id`` doesn't reference a known skill
    (should not happen in practice — ``source_skill_id`` is an ``ON DELETE
    RESTRICT`` FK and admin-validated at write time).
    """
    # Local import: backend.agents.groups.base is a fairly heavy module
    # (mcp/oauth/telemetry deps); importing it lazily here keeps it out of
    # every automations import that doesn't dispatch an ai_step.
    from backend.agents.groups.base import PersonaSubagent

    skill = await _automation_ai_step.get_skill_by_id(db, skill_id)
    if skill is None:
        raise ValueError(f"ai_step source_skill_id {skill_id} does not reference a known skill")

    if persona_id is None:
        persona_id, persona_name = await _pick_skill_persona(
            db, owner_id=owner_id, audit_event_id=audit_event_id, skill=skill
        )
    else:
        persona_name = await _check_run_persona(
            db,
            owner_id=owner_id,
            audit_event_id=audit_event_id,
            persona_id=persona_id,
            skill=skill,
        )

    usage_acc: list[dict] = []
    seq_ref = [0]
    blocked = await _screen_prompt_or_none(
        db,
        owner_id=owner_id,
        audit_event_id=audit_event_id,
        prompt=prompt,
        seq_ref=seq_ref,
        usage_acc=usage_acc,
    )
    if blocked is not None:
        return blocked

    resume = _usable_resume(resume, persona_id, skill.id)
    # The owner's level, resolved once for the step (a chat turn resolves the asker's).
    detail_level = await _automation_ai_step.owner_detail_level(db, owner_id)
    subagent_result = await PersonaSubagent(persona_id, skill.id, detail_level).run(
        user_id=owner_id,
        audit_event_id=audit_event_id,
        sequence=seq_ref[0],
        message=prompt,
        db=db,
        usage_out=usage_acc,
        resume=resume,
        # No consult_persona for automations —
        # explicit, not just the parameter's default, so the intent survives
        # a future signature change.
        consultable=(),
    )
    seq_ref[0] = subagent_result.next_sequence

    # A tool-less personal skill's note was screened
    # with the prompt inside the run and blocked — no model call was made.
    if subagent_result.policy_refusal is not None:
        return SupervisorResult(
            response=subagent_result.policy_refusal,
            persona_id=persona_id,
            persona_name=persona_name,
            usage=_aggregate_usage(usage_acc),
            policy_blocked=True,
        )

    # The maintainer's decision, "deliver, but mark it":
    # detect on `calls` being empty, not on `direct_answer is not None` —
    # `SubagentRunResult.direct_answer`'s docstring guarantees only "always
    # None when `calls` is non-empty", not the converse (the cap-exhausted
    # shape returns `calls=[]` with `direct_answer` None). `not
    # calls` asks the question this flag answers: did any tool result ground
    # this response at all. A skill that DECLARES no tools (a
    # pure-instruction skill) answers from its instructions by design, so it
    # is not marked; one whose declared tools were all left out this run
    # (profile-denied, disabled server) still is.
    tool_less = not subagent_result.calls and not subagent_result.declares_no_tools
    response = await _persona_answer(
        db,
        persona_id=persona_id,
        skill_id=skill.id,
        subagent_result=subagent_result,
        prompt=prompt,
        audit_event_id=audit_event_id,
        seq_ref=seq_ref,
        usage_acc=usage_acc,
        detail_level=detail_level,
    )
    return SupervisorResult(
        response=response,
        persona_id=persona_id,
        persona_name=persona_name,
        skill_name=subagent_result.skill_name,
        mcp_server_name=subagent_result.mcp_server_name,
        mcp_server_id=subagent_result.mcp_server_id,
        mcp_tool=subagent_result.mcp_tool,
        arguments=subagent_result.arguments,
        tool_result=subagent_result.tool_result,
        usage=_aggregate_usage(usage_acc),
        dispatch_via=subagent_result.dispatch_via,
        tool_less=tool_less,
    )


async def run_free_prompt_step(
    db: AsyncSession,
    *,
    owner_id: UUID,
    audit_event_id: UUID,
    persona_id: UUID | None,
    prompt: str,
    resume: ResumeState | None = None,
) -> SupervisorResult:
    """Run a ``free_prompt`` ai_step: a persona turn with the step's prompt —
    ``PersonaSubagent(P, None)``, P's attached tools under the autonomy
    ceiling, its prompt and model, its own text the output.

    *persona_id* — P for an admin blueprint (``run_graph``'s pick); ``None``
    for the owner's own automation, whose P is their first connected,
    usable persona in picker order (``NoRunPersonaError`` before any model
    call when they reach none). The Chat Policy guard screens *prompt*
    first, as on every path. P's usability (connected, enabled) is
    re-checked by the run itself (``PersonaSubagent._load`` raises
    ``RBACDeniedError``)."""
    from backend.agents.groups.base import PersonaSubagent

    if persona_id is None:
        found = await _automation_ai_step.first_usable_persona(db, owner_id)
        if found is None:
            write_trace_event(
                audit_event_id,
                0,
                TraceEventType.RBAC_DENIED,
                "automation",
                {"reason": "no_run_persona"},
            )
            raise NoRunPersonaError(
                f"User {owner_id} reaches no persona to run a free_prompt step as"
            )
        persona_id, persona_name = found
    else:
        persona = await _automation_ai_step.get_persona(db, persona_id)
        persona_name = persona.name if persona is not None else None

    usage_acc: list[dict] = []
    seq_ref = [0]
    blocked = await _screen_prompt_or_none(
        db,
        owner_id=owner_id,
        audit_event_id=audit_event_id,
        prompt=prompt,
        seq_ref=seq_ref,
        usage_acc=usage_acc,
    )
    if blocked is not None:
        return blocked

    resume = _usable_resume(resume, persona_id, None)
    # The owner's level, resolved once for the step (a chat turn resolves the asker's).
    detail_level = await _automation_ai_step.owner_detail_level(db, owner_id)
    subagent_result = await PersonaSubagent(persona_id, None, detail_level).run(
        user_id=owner_id,
        audit_event_id=audit_event_id,
        sequence=seq_ref[0],
        message=prompt,
        db=db,
        usage_out=usage_acc,
        resume=resume,
        consultable=(),
    )
    seq_ref[0] = subagent_result.next_sequence
    response = await _persona_answer(
        db,
        persona_id=persona_id,
        skill_id=None,
        subagent_result=subagent_result,
        prompt=prompt,
        audit_event_id=audit_event_id,
        seq_ref=seq_ref,
        usage_acc=usage_acc,
        detail_level=detail_level,
    )
    return SupervisorResult(
        response=response,
        persona_id=persona_id,
        persona_name=persona_name,
        mcp_server_name=subagent_result.mcp_server_name,
        mcp_server_id=subagent_result.mcp_server_id,
        mcp_tool=subagent_result.mcp_tool,
        arguments=subagent_result.arguments,
        tool_result=subagent_result.tool_result,
        usage=_aggregate_usage(usage_acc),
        dispatch_via=subagent_result.dispatch_via,
    )
