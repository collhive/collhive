"""Automation runner — resolves a run's root and delegates to the DAG executor.

Called by the scheduler for each due automation, by a manual "Run now", and
(via ``backend.automations.manual_run``) by an inbound webhook delivery.
``run_automation`` is the ONE public entry all three go through
— it never executes steps itself any more. Its job is:

1. Fast-fail on a missing OWNER (``run_graph`` resolves the owner's
   ``users.role`` itself — see the comment at that check).
2. Resolve the RUN ROOT — the fired trigger step (see "Root
   resolution" below).
3. The structural check — an automation with real (non-trigger)
   steps but ZERO edges (or only a trigger step) is unrunnable; fail loudly
   rather than silently dispatching nothing forever.
4. Delegate to ``backend.automations.graph_runner.run_graph``, which walks
   the DAG rooted at that step and OWNS the full error-handling matrix,
   monitoring/delivery conversations, the autonomy ceiling, and the
   success/failure status transitions described below — see that module's
   docstring for the authoritative error matrix (mirrors the one this file
   used to implement inline, before the DAG executor replaced the linear
   role+position loop in this change).

Root resolution
---------------
The DAG executor needs exactly one root trigger step per run — the old
linear loop didn't care which trigger fired since it always walked the
whole body regardless. ``run_automation`` accepts an optional
``trigger_step_id`` and resolves the root via ``_resolve_trigger_root``:

  scheduled  — the scheduler already claims a SPECIFIC due trigger step
               (``backend/automations/scheduler.py``); it always passes
               ``trigger_step_id=<the claimed step's id>``.
  webhook    — the trigger step the webhook sidecar is keyed to
               (``automation_trigger_webhooks.step_id``
               ). The webhook endpoint reaches this function via
               ``start_manual_run``, which threads the step id through.
  manual     — "Run now" has no fired trigger. HYBRID rule: exactly one
               trigger step on the automation ⇒ used implicitly (today's
               only reachable case — ``create_automation`` always builds
               exactly one trigger); more than one ⇒
               ``_resolve_trigger_root`` raises (multi-trigger *authoring*
               doesn't exist yet, so this is unreachable via today's UI).
               The manual "Run now" HTTP endpoint
               (``backend.api.automations.run_automation_now``)
               pre-checks this SAME ambiguity synchronously, BEFORE ever
               calling ``start_manual_run`` — replying 400 immediately —
               because a manual run executes in a detached background task
               that cannot turn an exception raised here into an HTTP
               response after the fact (see that endpoint's docstring).
               ``run_automation``'s own resolution is therefore a second,
               defensive line for any future direct caller, not the
               mechanism that actually produces the 400 in production.

``last_error`` (Part B) — a human-readable "why" persisted onto
``automations.last_error``, cleared on every successful run (and on the
``/resume`` endpoint). Two-tier discipline: a friendly, delivered chat
message (OAuth, autonomy-ceiling, clarification, policy-block — all handled
inside ``run_graph`` now) persists that SAME string — no re-composition; a
generic failure (root-resolution failure, the structural check, or
any unhandled exception inside ``run_graph``) persists a fixed sanitized
string (``AUTOMATION_GENERIC_ERROR_MESSAGE``) — the real exception is
logged, never persisted, since it can carry internal paths/stack
detail/secrets.

Monitoring vs. delivery (split)
----------------------------------------------------------------
Every run appends to the automation's own MONITORING conversation
(``automations.conversation_id``, created on first use and reused thereafter —
see ``_get_or_create_conversation``), not a fresh throwaway conversation per
run. Each ai_step's rendered prompt is persisted as a ``user`` message
*before* the Supervisor call, so the run reads like a conversation the owner
started rather than a floating, unexplained reply. The prompt, the
successful result, and any error/clarification/ceiling notice are ALL tagged
with the same ``automation_run_id`` (minted once per run) — this is what
lets the frontend draw a divider between runs and lets
``load_history_for_llm`` find "where does history start" for a follow-up the
owner types into that conversation. Growth is deliberately left unbounded in
v1.

The monitoring conversation is the run record and is
**decoupled from delivery**: a successful ai_step's result is persisted to
monitoring unconditionally, right where the result is produced (inside the
ai_step branch below, on the ``AuditStatus.SUCCESS`` path) — NOT by a
``delivery`` step. This is forward-compatible with delivery methods that
have no chat conversation at all (e.g. the outbound webhook delivery): the
result still lands in monitoring either way. The result lands in monitoring
**exactly once** per successful ai_step — never on the
clarification/policy-blocked paths (those already get their own message via
``graph_runner.py``'s exception handlers — moved there from this file's
now-deleted linear loop — unaffected by this change).

A ``delivery`` step (``block.kind == AutomationBlockKind.DELIVERY``) is
dispatched by ``graph_runner.py``'s ``_default_step_executor``
(that dispatch decision moved out of this file's now-deleted
linear loop; ``_resolve_delivery_conversation``/``_deliver_message``/
``_deliver_webhook`` below remain the REUSED primitives it calls), which
branches on ``block.subtype``:

  ``chat``    — posts the result to a SEPARATE, user-facing conversation —
                resolved by ``_resolve_delivery_conversation`` per the
                delivery block's ``config.conversation_mode``
                (``ConversationMode`` — ``per_run`` default: a new
                conversation every delivery; ``single``: get-or-create the
                delivery step's ``delivery_conversation_id``
                (scoped per step, not per automation) and reuse it).
                See the design decisions for the
                full design. The delivered message is tagged with the same
                ``automation_run_id`` as everything else in the run, so
                ``automation_run_id`` remains the sole traceability link
                between a delivery conversation's messages and their
                source run — no monitoring-vs-delivery labeling is added
                anywhere (out of scope, see the same comment).
  ``webhook`` — POSTs the result to the automation's
                configured outbound URL, signed (see
                ``backend/automations/delivery_webhook.py`` and
                ``_deliver_webhook`` below). Has NO chat conversation of
                its own — the result already landed in monitoring
                unconditionally (above), which is exactly what makes this
                delivery method safe: a failed outbound POST (network
                error, non-2xx, an SSRF re-validation reject) is caught,
                logged, and noted in monitoring — it NEVER crashes the run
                or changes the automation's status.

Run-as-user guarantee
---------------------
Every ai_step dispatches as ``owner_id`` — a service-account call path does
not exist. The dispatch is one of two Source
modes (``backend.automations.ai_step_dispatch.run_free_prompt_step`` /
``run_library_skill_step``, called from ``_execute_ai_step`` below), never
``Supervisor.run`` directly — see that module's docstring. Both run as one
of the owner's personas, ``owner_id``-scoped,
inside the SAME ``ceiling_context("read_only")``.
Scheduled runs never pass ``message_history`` — every run starts with a
clean context; that is the other half of the run-boundary-is-context-
boundary rule.

Manual runs
-------------------------
``POST /api/automations/{id}/run`` ("Run now") calls this SAME function via
``backend/automations/manual_run.py`` — no parallel run path exists. The only
difference is the ``trigger`` kwarg (tagged onto the audit row as
``automation_trigger``) and that the caller does not touch ``next_run_at``
afterwards (a manual run does not reschedule). The autonomy ceiling is
unconditionally read_only regardless of trigger — a human clicked the button,
but nobody is approving individual tool calls at dispatch time, which is
exactly the condition the ceiling exists for. A manual run is also allowed
regardless of the automation's ``enabled``/``status`` (the caller is
responsible for that — this function itself never checks either); a
successful run clears an ``error`` status, since that's the whole point of
letting someone re-run a broken automation to verify a fix.

Webhook runs (runtime slice)
----------------------------------------
``POST /api/automations/webhooks/{webhook_id}`` also calls this SAME function
via ``backend/automations/manual_run.py`` (``trigger=AutomationTrigger.WEBHOOK``,
``extra_context={"webhook_payload": ...}``). Unlike a manual run, the webhook
ENDPOINT itself (not this function) enforces ``enabled``/``status=='active'``
before ever starting a run — an external, secret-bearing-but-anonymous caller
does not get the "explicit human intent overrides stored state" treatment a
logged-in owner's click gets. The read-only ceiling and run-as-owner
guarantee are identical to every other trigger; a leaked webhook secret can
trigger read-only runs, never mutate anything.
"""

from __future__ import annotations

import logging
import sys
import time
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from backend.agents.automation_ctx import ceiling_context
from backend.agents.exceptions import RBACDeniedError, SkillUnavailableError
from backend.agents.llm import (
    CutOff,
    TurnModels,
    release_session_during_retry_waits,
    turn_models,
    watch_cut_off,
)
from backend.agents.resume import ResumeState, TurnGathered, turn_gathered
from backend.automations.ai_step_dispatch import (
    run_free_prompt_step,
    run_library_skill_step,
)
from backend.automations.delivery_webhook import decrypt_delivery_secret, send_delivery_webhook
from backend.automations.run_failure import run_error_code
from backend.constants import (
    AI_STEP_CUT_OFF_NOTE,
    AI_STEP_TOOL_LESS_PREFIX,
    AUTOMATION_GENERIC_ERROR_MESSAGE,
    AUTOMATION_MAX_TOKENS,
)
from backend.db.constants import (
    AiStepSource,
    AttachmentOrigin,
    AuditStatus,
    AutomationStatus,
    AutomationTrigger,
    ConversationMode,
    StepRole,
)
from backend.environments.context import (
    DeliveredFile,
    OutputCollector,
    RunFile,
    SessionOwner,
    output_collector,
    run_output_files,
    session_owner,
)
from backend.services._automations_engine import (
    automation_has_edges,
    get_conversation_by_id,
    get_delivery_webhook_by_instance_step,
    get_delivery_webhook_legacy,
    get_pinnable_persona,
    get_user_by_id,
    load_automation_steps,
    record_cut_off_step,
)
from backend.services._conversations_persistence import (
    create_conversation,
    persist_assistant_message,
    persist_message_attachments,
    persist_user_message,
)
from backend.services._conversations_personas import persist_conversation_personas
from backend.services.automation_names import effective_name
from backend.services.environment_files import copy_attachments_to_message
from backend.services.failed_turn_audit import failed_turn_audit
from backend.telemetry.writer import write_audit_event

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.automations.rerun import RerunPlan, StepRecord
    from backend.db.models.automations import (
        Automation,
        AutomationInstance,
        AutomationInstanceStep,
        AutomationStep,
    )
    from backend.db.models.conversations import Conversation

logger = logging.getLogger(__name__)


class _UnattendedRunNeedsAttention(Exception):
    """Internal control-flow signal: an ai_step result needs a human, but no
    human is present in an automation run.

    Raised when ``SupervisorResult.clarification_request`` is set (the
    Supervisor asked a clarifying question instead of doing the work) or
    ``policy_blocked`` is True (the chat-policy guard refused the turn).
    Caught by the caller's outer try/except alongside ``OAuthConsentRequired``
    (``backend/automations/graph_runner.py::run_graph``)
    — raising (rather than branching inline) gets "stop processing
    further steps" for free: it unwinds before a subsequent ``delivery`` step
    can re-deliver the (non-)result a second time, and before a "success"
    outcome can be recorded.
    """

    def __init__(self, *, reason: str, clarification_request: str | None = None) -> None:
        self.reason = reason  # "clarification" | "policy_blocked"
        self.clarification_request = clarification_request
        super().__init__(reason)


def _render_prompt(template: str, params: dict) -> str:
    """Substitute ``{key}`` placeholders in *template* with values from *params*.

    Only keys present in *params* are substituted.  Unknown placeholders are
    left verbatim — the LLM sees them as literal text, which is safer than
    raising an error that would crash the run.

    ``str.format_map`` is used with a defaultdict-like mapping so missing keys
    silently become ``{key}`` again rather than raising ``KeyError``.
    """

    class _SafeDict(dict):
        def __missing__(self, key: str) -> str:  # type: ignore[override]
            return f"{{{key}}}"

    return template.format_map(_SafeDict(params))


async def _execute_ai_step(
    db: AsyncSession,
    *,
    automation: Automation,
    automation_instance_id: UUID,
    owner_id: UUID,
    user_role_name: str,
    conversation: Conversation,
    ceiling: str,
    prompt: str,
    automation_run_id: UUID,
    trigger: str,
    source: str | None,
    source_skill_id: UUID | None,
    usage_accumulator: dict[str, int] | None = None,
    run_persona_id: UUID | None = None,
    cut_off_out: list[CutOff] | None = None,
    resume: ResumeState | None = None,
    step_record: StepRecord | None = None,
) -> str:
    """Run one ai_step to completion: persist the prompt, dispatch it per its
    Source, write the audit event, classify the
    result, and — on success — record it to ``conversation`` (the monitoring
    thread).

    Originally extracted, byte-identical, from ``run_automation``'s inline
    for-loop body as a REUSABLE per-step primitive; that
    loop was deleted (the DAG executor took over
    dispatch entirely), so this function's only caller now is
    ``backend/automations/graph_runner.py`` — see that module's docstring
    for why sharing this primitive, rather than reimplementing it, was the
    safer refactor.

    ``source``/``source_skill_id`` select which of
    the two ``backend.automations.ai_step_dispatch`` helpers actually makes
    the model call — see that module's docstring for what each does. This
    function no longer calls ``Supervisor.run`` directly; everything BELOW
    the dispatch call (classification, audit write, delivery) is unchanged
    from before that split, which is exactly the point — both Source modes
    return a ``SupervisorResult``-shaped object so this shared tail needs no
    per-branch special-casing. The Chat Policy guard (deleted-not-extended
    in the fifth rebuild — see
    ``ai_step_dispatch.py``'s module docstring) screens *prompt* itself,
    inside the dispatch helper — there is no separate params/namespace
    threading through this function any more.

    ``automation_instance_id`` is written onto
    the audit row alongside ``automation.id`` — see
    ``audit_tool_calls.automation_instance_id``'s own column docstring.
    ``run_persona_id`` is the persona
    ``run_graph`` resolved for a run of an admin blueprint (the one through
    which the owner reaches it); the step runs as that persona. ``None`` —
    the owner's own automation — lets the dispatch helper pick the persona
    per step (the first of the owner's personas
    offering the step's skill; for a ``free_prompt`` step, their first
    persona).

    ``usage_accumulator``, when given (``graph_runner.py`` always passes
    ``ctx.token_usage``), has this call's token usage ADDED into it in
    place — the simplest true source for ``automation_runs.token_usage``
    (see ``run_graph``'s module docstring for why this is accumulated live
    rather than re-queried from ``audit_tool_calls`` after the run).

    ``resume`` / ``step_record``: a Continue passes the failed
    step's stored tool calls (``resume`` — replayed to the model, none
    dispatched again); every call hands back, in ``step_record``, the calls a
    failure left (``resume`` of the record, the ``ResumeState``, combined
    with the resumed ones) and the mutating tools it dispatched.

    Raises ``_UnattendedRunNeedsAttention`` when the result needs a human
    (clarification / policy-blocked) — the caller's existing exception
    handling is unchanged. Returns the result string on success (also
    already persisted to ``conversation``).
    """
    # Read the automation's id ONCE, here, before anything can
    # roll `db` back. The dispatch below can roll the session back before it
    # raises (the OAuth token refresh in `backend/identity/tokens.py` does on
    # a transient IdP failure or an invalid grant), which expires every
    # instance on it — `automation` included — and the `finally`'s audit
    # write then read `automation.id` off an expired row: `MissingGreenlet`,
    # the audit row lost, and the original exception (the one the graph
    # runner routes on) replaced by it.
    automation_id = automation.id

    # --- persist the rendered prompt as a user message, before the -----
    # dispatch call. Makes the run readable as an actual
    # conversation ("Summarise my unread emails" → the reply) instead of
    # a floating, unexplained assistant message, and ensures a prompt
    # message exists in the conversation even if the call below raises
    # (OAuthConsentRequired / AutonomyCeilingError) before producing a
    # result — those deliveries below reuse this same automation_run_id.
    #
    # `conversation` (the MONITORING thread, `ctx.conversation`) may
    # already be expired here — a `for_each` loop body calls
    # `_execute_ai_step` once per iteration with the SAME conversation
    # object reference (never re-fetched between iterations, unlike a
    # `delivery` step's conversation — see `_deliver_message`'s own
    # docstring), so a prior iteration's monitoring-write savepoint
    # rollback (e.g. a `uq_messages_conv_seq` collision, absorbed inside
    # `_deliver_message`) leaves it dirtied-then-expired for every
    # iteration after (a residual case). `persist_user_message` itself now refreshes
    # its `conversation` argument before touching it, for exactly this
    # reason — see that function's own docstring in
    # `_conversations_persistence.py` rather than duplicating the
    # rationale at every call site.
    await persist_user_message(db, conversation, prompt, automation_run_id=automation_run_id)

    # --- dispatch per Source, as owner, inside read-only ceiling ----------
    # No message_history is passed: a scheduled run always starts with a
    # clean context (the other half of the run-boundary-is-context-
    # boundary rule — see the module docstring).
    audit_event_id = uuid4()
    sup_result = None
    status = AuditStatus.ERROR
    latency_ms: int | None = None
    ai_step_result: str = ""
    cut_off: CutOff | None = None
    # Files this step's environment calls
    # deliver out of /work/out, bounded per step like a chat turn's.
    step_files = OutputCollector()
    # Mirrors chat.py: `sup_result` stays None on a denial (it
    # raises before one exists), so these carry the denied persona/skill name
    # from the RBACDeniedError itself for the audit write in `finally`
    # below. Admin-audit-only — never surfaced to the automation owner.
    # `SkillUnavailableError` carries the same two fields for
    # the same reason and populates these identically — a disabled-skill/
    # persona denial also raises before `sup_result` exists.
    denied_persona_name: str | None = None
    denied_skill_name: str | None = None
    # The step records the tool calls it gathers and the writes it
    # dispatches (the same per-turn records chat keeps for its own resume).
    # (Local import: ``groups.base`` is heavy; see ``ai_step_dispatch``.)
    from backend.agents.groups.base import TurnWrites, resume_state_of, turn_dispatched_writes

    gathered = TurnGathered()
    step_writes = TurnWrites()
    if resume is not None:
        step_writes.seed(resume.writes)
    gathered_token = turn_gathered.set(gathered)
    # The models the step actually called, for its audit row.
    step_models = TurnModels()
    models_token = turn_models.set(step_models)
    writes_token = turn_dispatched_writes.set(step_writes)
    resume_kwargs = {"resume": resume} if resume is not None else {}
    _t0 = time.monotonic()
    try:
        # A model retry's wait — the guard's, the
        # persona run's — commits the step's session first, so it never
        # pins a pooled connection "idle in transaction".
        # The step's environment sessions belong to the
        # run — one per (run, environment), ended when the run ends.
        with (
            release_session_during_retry_waits(db),
            session_owner(SessionOwner(automation_run_id=automation_run_id)),
            output_collector(step_files),
            watch_cut_off() as step_cut_off,
        ):
            async with ceiling_context(ceiling):
                # UsageLimits: token cap + request cap prevent runaway runs.
                # Pydantic-ai applies these limits per-agent-run; the dispatch
                # helpers forward them via llm.py's run_agent_with_retry, which
                # applies the tight LLM_REQUEST_LIMIT safety net by default.
                # AUTOMATION_MAX_TOKENS provides a second cap: we check usage
                # on the result and log/warn if exceeded, below.
                if source == AiStepSource.FREE_PROMPT:
                    sup_result = await run_free_prompt_step(
                        db=db,
                        owner_id=owner_id,
                        audit_event_id=audit_event_id,
                        persona_id=run_persona_id,
                        prompt=prompt,
                        # Only when set: a call without the keyword is the shape
                        # every double of the dispatch helpers already has.
                        **resume_kwargs,
                    )
                elif source == AiStepSource.LIBRARY_SKILL:
                    if source_skill_id is None:
                        # The DB pairing CHECK (ck_automation_blocks_source_skill_pairing)
                        # makes this unreachable in practice — but a bare `assert` is
                        # stripped under `python -O`, and an explicit raise costs
                        # nothing and keeps this branch as loud as the NULL-source
                        # branch below it on any future path that reaches here with
                        # an inconsistent in-memory block (e.g. a stale ORM object
                        # mutated after load, bypassing the DB entirely).
                        raise ValueError(
                            f"automation {automation_id} ai_step block has source="
                            "'library_skill' but no source_skill_id — cannot dispatch"
                        )
                    sup_result = await run_library_skill_step(
                        db=db,
                        owner_id=owner_id,
                        audit_event_id=audit_event_id,
                        persona_id=run_persona_id,
                        skill_id=source_skill_id,
                        prompt=prompt,
                        # Only when set: a call without the keyword is the shape
                        # every double of the dispatch helpers already has.
                        **resume_kwargs,
                    )
                else:
                    raise ValueError(
                        f"automation {automation_id} ai_step block has no valid source "
                        f"(got {source!r}) — cannot dispatch"
                    )

        ai_step_result = sup_result.response
        # The answer ended on the model's output
        # limit — the partial text is kept (it flows on unchanged); the run
        # row counts the step and the monitoring thread says so below.
        cut_off = step_cut_off.info
        if cut_off is not None:
            await record_cut_off_step(db, automation_run_id)
            if cut_off_out is not None:
                cut_off_out.append(cut_off)
        if sup_result.tool_less:
            # ("deliver, but mark it"): the
            # library_skill dispatch's pinned tool loop made zero
            # successful tool calls this turn (SupervisorResult.tool_less —
            # see ai_step_dispatch.py::run_library_skill_step). The run
            # still classifies SUCCESS below — this only marks the text so
            # an owner/admin can tell it's the model's own words, not
            # retrieved data. Mutating `ai_step_result` (not `sup_result`)
            # means the mark reaches every consumer of this variable — the
            # monitoring-thread `_deliver_message` call below, the string
            # this function returns (which flows into
            # `namespace[output_key]` and on into a downstream `delivery`
            # step's content, via `graph_runner.py`'s
            # `_default_step_executor`), and — since `response_summary`
            # below is populated from `ai_step_result`, not
            # `sup_result.response` — the audit row an admin reviews in
            # Audit Logs — from this single assignment.
            ai_step_result = f"{AI_STEP_TOOL_LESS_PREFIX}\n\n{ai_step_result}"

        # --- token budget check (advisory) ----------------------------
        usage = sup_result.usage or {}
        total_tokens = (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)
        # Accumulate this call's usage into the RUN's running
        # total (see the docstring above and run_graph's module docstring)
        # — the simplest true source for automation_runs.token_usage.
        if usage_accumulator is not None:
            usage_accumulator["input_tokens"] = usage_accumulator.get("input_tokens", 0) + (
                usage.get("input_tokens") or 0
            )
            usage_accumulator["output_tokens"] = usage_accumulator.get("output_tokens", 0) + (
                usage.get("output_tokens") or 0
            )
            usage_accumulator["requests"] = usage_accumulator.get("requests", 0) + (
                usage.get("requests") or 0
            )
        if total_tokens > AUTOMATION_MAX_TOKENS:
            logger.warning(
                "Automation %s ai_step consumed %d tokens (cap=%d)",
                automation_id,
                total_tokens,
                AUTOMATION_MAX_TOKENS,
            )

        # --- classify the result --------------------------
        # An unattended run has nobody to answer a clarifying question,
        # and a policy-blocked turn accomplished nothing — neither is a
        # success. Mirrors chat.py's interactive-turn classification,
        # including precedence (policy_blocked wins over
        # clarification_request — both can't be true at once today, but
        # if they ever were, a policy block is the more serious reason).
        #
        # clarification_request is PERMANENTLY unreachable for either
        # ai_step_dispatch.py branch:
        # free_prompt's Agent has output_type=str with no clarify option,
        # and library_skill's tool loop has none either — neither can ever
        # set this field, so this elif never fires today. Left in (not
        # removed) deliberately: the classification stays generic against
        # the SupervisorResult dataclass, matching chat.py's own shape, and
        # costs nothing to keep. policy_blocked, by contrast, IS reachable
        # again as of the screen-everything rule — see ai_step_dispatch.py's module
        # docstring's "Chat Policy" section for the sender this classifier
        # was already correctly waiting for.
        if sup_result.policy_blocked:
            status = AuditStatus.POLICY_BLOCKED
        elif sup_result.clarification_request is not None:
            status = AuditStatus.CLARIFICATION_REQUESTED
        else:
            status = AuditStatus.SUCCESS

    except RBACDeniedError as exc:
        # Mirrors chat.py's `except RBACDeniedError`
        # branch: without this, `status` stayed at its initialised
        # AuditStatus.ERROR and a genuine RBAC denial (the pinned-skill
        # persona gate in ai_step_dispatch.py::run_library_skill_step, or a
        # per-call check_access denial in its tool loop) audited
        # indistinguishably from an unexpected crash. Re-raised unchanged —
        # this function's caller (graph_runner.py::run_graph, and its
        # for_each per-iteration handling) still needs the exception itself
        # to drive the owner-facing "needs attention" branch; only the
        # audit `status` written by the `finally` below changes.
        status = AuditStatus.RBAC_DENIED
        # Admin-audit-only — see the field declarations above.
        denied_persona_name = exc.persona_name
        denied_skill_name = exc.skill_name
        raise

    except SkillUnavailableError as exc:
        # Mirrors the RBACDeniedError branch immediately above
        # exactly: without this, `status` stayed at its initialised
        # AuditStatus.ERROR and a disabled-skill/persona denial (the
        # `enabled`-axis gate in ai_step_dispatch.py::run_library_skill_step)
        # audited indistinguishably from an unexpected crash. Re-raised
        # unchanged — graph_runner.py::run_graph's own SkillUnavailableError
        # branch (and its for_each per-iteration escape handling) needs the
        # exception itself; only the audit `status` written by the `finally`
        # below changes. Deliberately a DIFFERENT AuditStatus value than the
        # RBAC branch — SKILL_UNAVAILABLE, not RBAC_DENIED — even though the
        # plumbing is identical, so an admin reading Audit Logs can tell a
        # config/availability denial apart from an access-control one.
        status = AuditStatus.SKILL_UNAVAILABLE
        # Admin-audit-only — see the field declarations above. (It
        # carries the offering persona's name.)
        denied_persona_name = exc.group_name
        denied_skill_name = exc.skill_name
        raise

    finally:
        turn_gathered.reset(gathered_token)
        turn_models.reset(models_token)
        turn_dispatched_writes.reset(writes_token)
        # A step that failed has no `SupervisorResult` but still knows
        # what it was doing; the failure's code, phase and exception CLASS go on the row.
        failed = None
        if sup_result is None and status is not AuditStatus.SUCCESS:
            try:
                failed_exc = sys.exc_info()[1]
                failed = await failed_turn_audit(
                    gathered,
                    code=run_error_code(failed_exc) if failed_exc is not None else None,
                    routed=step_models.routing_id is not None,
                    error_type=type(failed_exc).__name__ if failed_exc is not None else None,
                )
            except Exception:
                logger.exception(
                    "Could not describe the failed step of automation %s", automation_id
                )
        if step_record is not None:
            step_record.writes = tuple(step_writes.labels)
            try:
                step_record.resume = resume_state_of(gathered, step_writes)
            except Exception:
                logger.exception(
                    "Could not build the resume record of automation %s", automation_id
                )
        # Files a step delivered before it failed are not lost: the run's
        # next message (the monitoring error message) carries them.
        failed_registry = run_output_files.get()
        if step_files.files and failed_registry is not None and status is not AuditStatus.SUCCESS:
            failed_registry.orphans.extend(step_files.files)
        latency_ms = int((time.monotonic() - _t0) * 1000)
        write_audit_event(
            event_id=audit_event_id,
            user_id=owner_id,
            user_role=user_role_name,
            status=status,
            # `sup_result` is None on a denial — fall back to
            # the name(s) captured off the RBACDeniedError above so this
            # row is populated the same way chat.py's is. `denied_*` stay
            # None on every non-denial path, so this is a no-op there.
            skill_group=(
                sup_result.persona_name
                if sup_result is not None
                else denied_persona_name or (failed.skill_group if failed else None)
            ),
            skill_name=(
                sup_result.skill_name
                if sup_result is not None
                else denied_skill_name or (failed.skill_name if failed else None)
            ),
            mcp_server=(
                sup_result.mcp_server_name
                if sup_result
                else (failed.mcp_server if failed else None)
            ),
            mcp_server_id=(
                sup_result.mcp_server_id
                if sup_result
                else (failed.mcp_server_id if failed else None)
            ),
            mcp_tool=sup_result.mcp_tool if sup_result else (failed.mcp_tool if failed else None),
            arguments=sup_result.arguments
            if sup_result
            else (failed.arguments if failed else None),
            supervisor_model_id=step_models.routing_id,
            subagent_model_id=step_models.answer_id,
            error_code=failed.error_code if failed else None,
            error_phase=failed.error_phase if failed else None,
            error_type=failed.error_type if failed else None,
            # ai_step_result (not sup_result.response): carries the
            # tool_less prefix, when set, into the audit row's
            # response_summary too — see the `AI_STEP_TOOL_LESS_PREFIX`
            # assignment above. `ai_step_result` is still "" (its
            # initialised default) on every non-success path, matching
            # `sup_result.response[:500]`'s prior `if sup_result else None`
            # behaviour exactly when sup_result is None; when sup_result is
            # set but a raise happened before `ai_step_result` was ever
            # assigned (the only such path is `RBACDeniedError`, which
            # never reaches the dispatch call at all — sup_result stays
            # None there too), this still degrades to "" rather than None,
            # which is the same "no summary" intent.
            response_summary=(ai_step_result[:500] if sup_result else None),
            latency_ms=latency_ms,
            token_usage=sup_result.usage if sup_result else None,
            automation_id=automation_id,
            automation_instance_id=automation_instance_id,
            automation_trigger=trigger,
        )

    # An unattended run can't answer a clarifying question, and a
    # policy-blocked turn did nothing — both are terminal for THIS run.
    # Raise so the caller stops further steps (no double delivery via a
    # subsequent `delivery` step) and marks the automation for the owner's
    # attention. Raised outside the finally so the audit event above is
    # written first either way.
    if status is AuditStatus.POLICY_BLOCKED:
        raise _UnattendedRunNeedsAttention(reason="policy_blocked")
    if status is AuditStatus.CLARIFICATION_REQUESTED:
        raise _UnattendedRunNeedsAttention(
            reason="clarification",
            clarification_request=sup_result.clarification_request,
        )

    # --- monitoring record ---------------------------
    # The only reachable path here has status == AuditStatus.SUCCESS
    # (both other outcomes raised above). Record the result to the
    # MONITORING conversation unconditionally — independent of whether
    # a `delivery` step exists at all, and independent of its
    # conversation_mode. This is what makes monitoring "the complete
    # run record" (forward-compatible with delivery methods that have
    # no chat conversation, e.g. the outbound webhook) and is the
    # ONLY place the successful result is written to `conversation`
    # (a `delivery` step, if any, writes to a SEPARATE conversation —
    # see _resolve_delivery_conversation). Writing it here, exactly
    # once per successful ai_step, is what guarantees the "exactly
    # once, not zero, not twice" invariant regardless of how many
    # (zero or more) delivery steps follow.
    stored_files = await _deliver_message(
        db,
        conversation,
        (
            f"{ai_step_result}\n\n{AI_STEP_CUT_OFF_NOTE}"
            if cut_off is not None
            else str(ai_step_result)
        ),
        automation_run_id=automation_run_id,
        # Only when the step delivered some: a call without the keyword is the
        # shape every caller (and double) of `_deliver_message` already has.
        **({"files": step_files.files} if step_files.files else {}),
    )
    # The run's chat deliveries attach these too (the registry is the run's).
    registry = run_output_files.get()
    if registry is not None and stored_files:
        registry.add(stored_files)

    return str(ai_step_result)


class AmbiguousTriggerRootError(RuntimeError):
    """Root resolution could not find exactly one trigger step
    to root this run on — either zero trigger steps (a structurally broken
    automation) or more than one with no explicit ``trigger_step_id`` to
    disambiguate. See ``_resolve_trigger_root`` and the module docstring's
    "Root resolution" section. A plain ``RuntimeError`` subclass — never
    carries anything beyond a static, sanitizable message."""


def _resolve_trigger_root(
    all_steps: list[AutomationStep],
    trigger_step_id: UUID | None,
) -> AutomationStep:
    """Resolve the fired trigger step that roots this run
    from an already-loaded list of the automation's own steps
    — no DB access here, ``run_automation`` loads ``all_steps`` once for
    both this and the structural check below.

    ``trigger_step_id`` given (scheduled: the step the scheduler claimed;
    webhook: the step its sidecar is keyed to) — load-and-validate it
    belongs to this automation and is a trigger step.

    ``trigger_step_id`` omitted (manual "Run now", today's only caller that
    omits it) — hybrid rule: exactly one trigger step on the automation ⇒
    used implicitly; more than one ⇒ raises (see the module docstring's
    "Root resolution" section for why the manual-run HTTP endpoint, not this
    function, is what actually turns that into a 400 in production).

    Raises ``AmbiguousTriggerRootError`` when no trigger step can be
    unambiguously resolved.
    """
    if trigger_step_id is not None:
        for step in all_steps:
            if step.id == trigger_step_id and step.role == StepRole.TRIGGER:
                return step
        raise AmbiguousTriggerRootError(
            f"trigger_step_id {trigger_step_id} is not a trigger step of this automation"
        )

    trigger_steps = [s for s in all_steps if s.role == StepRole.TRIGGER]
    if not trigger_steps:
        raise AmbiguousTriggerRootError("automation has no trigger step to root a run on")
    if len(trigger_steps) > 1:
        raise AmbiguousTriggerRootError(
            f"automation has {len(trigger_steps)} trigger steps; an explicit "
            "trigger_step_id is required to resolve which one fired a manual run "
            "(multi-trigger authoring is not available yet)"
        )
    return trigger_steps[0]


async def run_automation(
    db: AsyncSession,
    automation: Automation,
    instance: AutomationInstance,
    *,
    trigger: str = AutomationTrigger.SCHEDULED,
    extra_context: dict | None = None,
    trigger_step_id: UUID | None = None,
    rerun: RerunPlan | None = None,
) -> None:
    """Resolve this run's root trigger step and delegate to the DAG executor.

    ``instance`` is the specific
    ``AutomationInstance`` this run executes — the caller (scheduler,
    manual-run, webhook — via ``manual_run.py``) resolves it BEFORE calling
    this function; there is no fallback resolution here, deliberately (a
    caller that forgot to resolve one gets a ``TypeError`` at the call site,
    not a silently-wrong instance picked here). Must belong to *automation*
    (``instance.blueprint_id == automation.id``) — callers are trusted to
    pass a matching pair, mirroring every other engine primitive's
    caller-owns-the-session-and-its-invariants posture.

    Mutates *instance* in-place (status, last_run_at) — everything below the
    root-resolution / check is owned by
    ``backend.automations.graph_runner.run_graph`` (status transitions,
    ``last_error``, monitoring/delivery conversations, the autonomy ceiling
    — see that module's docstring). The three EARLY-exit branches in THIS
    function (owner missing, ambiguous trigger root, structural
    failure) write *instance* the same way ``run_graph`` does for every
    later failure — these three checks run before ``run_graph`` is ever
    reached, so they own that state themselves. *automation* itself is never
    mutated here (or anywhere below it) — its own runtime-state columns were
    dropped by migration 0094. Caller (the scheduler, or the
    manual/webhook trigger) commits per-automation
    so one failure does not roll back others.

    The passed *db* session is the caller's own session — no new session is
    opened here. All writes go through this session.

    ``trigger`` (``AutomationTrigger.SCHEDULED`` | ``.MANUAL`` | ``.WEBHOOK``)
    is tagged onto the audit row as ``automation_trigger`` — it does not
    change run behaviour (the ceiling, steps, and delivery are identical
    either way).

    ``extra_context`` (webhook runtime slice), when given, is
    merged into the root trigger step's params to build ``namespace["trigger"]``
    (``graph_runner.py``'s ``run_graph``) — the webhook endpoint passes
    ``{"webhook_payload": <json text>}`` here so a step's params can reach it
    via an explicit ``{trigger.webhook_payload}`` reference (the variable
    resolver), resolved BEFORE ``_render_prompt``'s flat ``{key}``
    substitution runs. This is a graph-model change from the old
    linear runner, which flattened trigger params + ``extra_context``
    directly into the ai_step's substitution dict so a ``prompt_template``
    could reference ``{webhook_payload}`` unwired — that implicit merge was
    REMOVED; reaching trigger data now always takes
    the explicit ``{trigger.*}`` step-params indirection (an unwired
    placeholder still renders, but WARNs — see ``graph_runner.py``'s
    ``_find_unsubstituted_placeholders``).

    ``trigger_step_id`` (new — see the module
    docstring's "Root resolution" section) identifies the fired trigger
    step. Scheduled and webhook callers always pass it; a manual "Run now"
    omits it, relying on the hybrid single-trigger-implicit rule.

    ``rerun`` is set by a Retry / Continue of a failed run: the
    new run is linked to it, and a Continue replays the finished steps'
    stored outputs and resumes the failed AI step from its stored calls.
    """
    # The owner is the INSTANCE's owner, not the blueprint's
    # (identical value for every private blueprint reachable today, but
    # instance.user_id is the one that stays correct once a shared blueprint
    # with N instances exists).
    owner_id: UUID = instance.user_id

    # --- fast-fail if the owner no longer exists ------------------------------------
    # A cheap existence check up front, before ever touching steps/edges.
    # run_graph performs this SAME check again (it needs the owner's role
    # name, this function no longer does — that resolution moved entirely
    # into run_graph once the per-step dispatch loop left this module), so
    # this is deliberately NOT redundant busywork: it's what lets a
    # non-existent owner fail without a wasted steps query.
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
        # An automation runs only while its owner is active; nothing is written to the
        # instance (nothing to repair on reactivation).
        logger.info("Automation %s not run: its owner %s is deactivated", automation.id, owner_id)
        return

    # --- load every step once — feeds BOTH root resolution and
    # the structural check below. ---------------------------------------
    all_steps = await load_automation_steps(db, automation.id)

    try:
        root_step = _resolve_trigger_root(all_steps, trigger_step_id)
    except AmbiguousTriggerRootError as exc:
        logger.error(
            "Automation %s could not resolve a run root (user %s): %s",
            automation.id,
            owner_id,
            exc,
        )
        instance.status = AutomationStatus.ERROR
        instance.last_error = AUTOMATION_GENERIC_ERROR_MESSAGE
        await db.commit()
        return

    # --- an automation with real (non-trigger) steps but ZERO
    # edges — or consisting of only a trigger step — is structurally
    # unrunnable. Fail LOUDLY (status='error' + an explanatory last_error)
    # rather than the legitimate zero-dispatch WARN `run_graph` already
    # implements for a condition that pruned every branch: that case can
    # dispatch something on a LATER run (data changes); this one never can,
    # until the graph itself is fixed. `create_automation` always writes a
    # complete edge chain and every pre-existing
    # automation was backfilled the same way, so this should be
    # unreachable in practice — it exists as a loud backstop against a
    # future edge-writing bug, against the "silent no-op" class of risk.
    non_trigger_steps = [s for s in all_steps if s.role != StepRole.TRIGGER]
    has_edges = False
    if non_trigger_steps:
        has_edges = await automation_has_edges(db, automation.id)

    if not non_trigger_steps or not has_edges:
        logger.error(
            "Automation %s is structurally unrunnable: %d non-trigger step(s), edges=%s",
            automation.id,
            len(non_trigger_steps),
            has_edges,
        )
        instance.status = AutomationStatus.ERROR
        instance.last_error = (
            "This automation has no connected steps and cannot run. Open it and "
            "reconnect its steps, then resume it."
        )
        await db.commit()
        return

    # --- delegate to the DAG executor. Deferred import: graph_runner.py
    # imports several primitives FROM this module (_execute_ai_step,
    # _render_prompt, _deliver_message, ...), so a top-level import here
    # would be circular (this module wouldn't have finished defining those
    # names yet when graph_runner.py tries to import them back). ------------
    from backend.automations.graph_runner import run_graph

    await run_graph(
        db,
        automation,
        instance,
        root_step,
        trigger=trigger,
        extra_context=extra_context,
        **({"rerun": rerun} if rerun is not None else {}),
    )


async def _get_or_create_conversation(
    db: AsyncSession, instance: AutomationInstance, automation: Automation
) -> Conversation:
    """Resolve the INSTANCE's own monitoring conversation, creating it on
    first use (re-pointed onto the instance
    — see ``AutomationInstance.conversation_id``'s
    own docstring).

    One conversation per instance, not one per run — ``instance.conversation_id``
    is set once and reused on every subsequent run. If the conversation was
    removed independently (the owner deleted it, or the retention reaper
    reaped it — ``conversation_id`` is ``ON DELETE SET NULL``, so the
    instance survives that), a fresh one is created and the instance is
    re-pointed at it. There is nothing else left to keep in sync — the
    blueprint's own ``conversation_id`` column this replaced no longer
    exists (migration 0094); ``automation_out`` and the
    sidebar read this instance row directly.

    The title is set explicitly to the BLUEPRINT's display name at creation
    time (the instance carries no display name of its own) — deterministic,
    no LLM call. This matters beyond cosmetics: leaving the title NULL would
    let the first run's second message (the ai_step result) trip
    ``conversation.message_count == 2``, which triggers LLM-based auto-title
    generation on every single run.
    """
    if instance.conversation_id is not None:
        conv = await get_conversation_by_id(db, instance.conversation_id)
        if conv is not None:
            return conv

    conv = await create_conversation(
        db, instance.user_id, title=effective_name(automation, instance)
    )
    instance.conversation_id = conv.id
    await db.commit()
    return conv


async def _pin_delivery_persona(
    db: AsyncSession, conversation_id: UUID, automation_id: UUID, owner_id: UUID
) -> None:
    """Pin *automation_id*'s persona (if pinnable) onto a freshly-created
    delivery conversation, owned by *owner_id* (tightened;
    re-keyed onto persona connections;
    first-in-order pin) — see
    ``get_pinnable_persona``'s own docstring for the rule: the first of the
    owner's connected, enabled personas that offer the automation, in the
    owner's persona-picker order. A no-op when that function returns
    ``None`` (none of the owner's connected, enabled personas offers the
    automation) — the conversation is then left with no persona selection,
    so a follow-up turn in it is refused (``PersonaSelectionRequiredError``
    — there is no Automatic mode) until the owner picks a
    persona in it (``PUT /api/conversations/{id}/personas``) or starts a
    new conversation.

    Called only at CREATION time, never on a reused ``single``-mode
    conversation's later deliveries — ``persist_conversation_personas``
    would raise on ``uq_conversation_personas_conversation_persona`` if
    called twice for the same (conversation, persona) pair, and re-pinning
    on every delivery is pointless once the first pin has landed.

    Wrapped in a SAVEPOINT and never re-raises (mirrors ``_deliver_message``/
    ``insert_automation_run_delivery``'s own "a bookkeeping write must never
    be able to poison the run" discipline — see ARCHITECTURE.md's
    Automations section) — a failure to pin merely leaves the conversation
    with no persona selection, exactly as if no connected persona offered
    this automation; it must never fail the delivery itself.
    """
    try:
        async with db.begin_nested():
            persona = await get_pinnable_persona(db, automation_id, owner_id)
            if persona is not None:
                await persist_conversation_personas(db, conversation_id, [persona])
    except Exception:
        logger.exception(
            "Failed to pin a persona onto delivery conversation %s (automation %s)",
            conversation_id,
            automation_id,
        )


async def _get_or_create_delivery_conversation(
    db: AsyncSession,
    instance: AutomationInstance,
    automation: Automation,
    instance_step: AutomationInstanceStep | None,
) -> Conversation:
    """Resolve *delivery_step*'s "single"-mode delivery conversation, creating it
    on first delivery (re-keyed onto the step
    by migration 0078; re-keyed onto the (instance,
    step) pair).

    Mirrors ``_get_or_create_conversation`` exactly, but for
    *instance_step*'s ``delivery_conversation_id`` instead of the instance's
    own ``conversation_id`` — a SEPARATE conversation from monitoring, reused
    across every "single"-mode delivery THIS delivery step makes for THIS
    owner (scoped per (instance, step), so N delivery steps on one automation
    — or N owners of one shared blueprint — don't collide on one thread). If
    it was removed independently (owner-deleted, or reaped — ``ON DELETE SET
    NULL``), a fresh one is created and the instance-step is re-pointed at
    it, same recreate-on-next-use semantics as monitoring. Takes no
    *delivery_step* parameter (unlike its caller, ``_resolve_delivery_
    conversation``) — the blueprint step's own ``delivery_conversation_id``
    column this replaced no longer exists (migration 0094),
    so there is nothing left on the step for this function to write.

    *instance_step* being ``None`` is defensive-only (should not happen —
    the write paths keep an instance-step row for every blueprint step);
    treated as "no stored conversation yet", same as a freshly-created one.
    """
    if instance_step is not None and instance_step.delivery_conversation_id is not None:
        conv = await get_conversation_by_id(db, instance_step.delivery_conversation_id)
        if conv is not None:
            return conv

    conv = await create_conversation(
        db, instance.user_id, title=effective_name(automation, instance)
    )
    if instance_step is not None:
        instance_step.delivery_conversation_id = conv.id
    await db.commit()
    await _pin_delivery_persona(db, conv.id, automation.id, instance.user_id)
    return conv


async def _resolve_delivery_conversation(
    db: AsyncSession,
    instance: AutomationInstance,
    automation: Automation,
    delivery_step: AutomationStep,
    instance_step: AutomationInstanceStep | None,
) -> Conversation:
    """Resolve the conversation *delivery_step* (a ``delivery/chat`` step)
    should post its result to — always a SEPARATE
    conversation from monitoring, per the delivery step's block's
    ``config.conversation_mode``:

      per_run (default, and the fail-safe for a missing/unrecognized value —
               e.g. the pre-existing seeded "Chat Delivery" block, whose
               config is ``{}``) — a brand-new conversation every delivery.
      single  — get-or-create *instance_step*'s ``delivery_conversation_id``
                (re-keyed onto the (instance, step) pair)
                and reuse it across every delivery this step
                makes for this owner.

    ``conversation_mode`` is validated at block-authoring time
    (``backend/schemas/automations.py::validate_chat_delivery_config``,
    called from ``backend/services/automation_blocks.py``);
    this function still treats anything other than the literal ``"single"``
    value as ``per_run`` rather than raising, since a runner mid-run is the
    wrong place to fail loudly over a config-authoring concern.
    """
    delivery_block = delivery_step.block
    config = (delivery_block.config if delivery_block else None) or {}
    mode = config.get("conversation_mode")
    if mode == ConversationMode.SINGLE:
        return await _get_or_create_delivery_conversation(db, instance, automation, instance_step)
    conv = await create_conversation(
        db, instance.user_id, title=effective_name(automation, instance)
    )
    await _pin_delivery_persona(db, conv.id, automation.id, instance.user_id)
    return conv


async def _deliver_message(
    db: AsyncSession,
    conversation: Conversation,
    content: str,
    *,
    automation_run_id: UUID,
    files: list[DeliveredFile] | None = None,
    copy_files: list[UUID] | None = None,
) -> list[RunFile]:
    """Persist *content* as an assistant message in the given conversation.

    *files* (files an execution environment delivered with a
    step) are stored as attachments of the message, origin ``sandbox_output``;
    *copy_files* (attachment ids already stored on an earlier message of this
    run, e.g. the monitoring message) are copied onto it, ciphertext to
    ciphertext. The message is stored first in a savepoint of its own and the
    files in a second one: a failed message stores nothing, a failed file
    write leaves the message without its files (logged); neither fails the
    run. Files a FAILED step delivered (``RunOutputFiles.orphans``) go with
    the next message of the run, which is the monitoring error message.
    Returns the stored files (empty when there were none, or the delivery
    failed).

    Despite the name, this is a generic "persist an assistant message, tagged
    with the run id" helper — the caller passes either the
    automation's MONITORING conversation (the always-on run record) or a
    resolved DELIVERY conversation (``_resolve_delivery_conversation``); this
    function itself has no opinion on which. ``automation_run_id`` tags the
    message so the frontend can group it under the
    correct run divider and so ``load_history_for_llm`` can find the most recent
    run boundary without joining ``audit_tool_calls``.

    Wrapped in a SAVEPOINT (``db.begin_nested()``)
    — ``persist_assistant_message`` writes AND commits (see
    its own docstring), so a DB error raised anywhere in that call (e.g. a
    ``uq_messages_conv_seq`` collision from a concurrent writer into the
    same conversation) would otherwise abort the AMBIENT transaction; the
    ``except`` below then only logs it, silently leaving the caller's own
    transaction unusable for everything after this call — including, on
    ``graph_runner.py``'s success path, the run-closing upsert itself. The
    savepoint means a failure here rolls back only this one message, never
    the run around it — this function's job is "never crash the run",
    which an aborted ambient transaction would defeat just as surely as a
    raised exception.

    ``conversation`` is refreshed inside the savepoint as defence in depth:
    no caller hands this function an already-expired object today (the
    delivery step re-fetches through ``db.get``, which un-expires an
    identity-mapped instance, and ``_deliver_webhook``'s except block
    refreshes explicitly), but a bare,
    non-``await``ed attribute read on an expired ORM object raises
    ``MissingGreenlet`` under this project's async engine. A rolled-back
    savepoint expires EVERY column of a dirty object, PRIMARY KEY included
    (corrects this docstring's
    earlier, empirically-wrong claim that a PK read is the one exception to
    that rule: it isn't, an object survives a rollback unexpired only when
    it was never dirtied inside the savepoint in the first place). So
    ``conversation_user_id`` is captured via ``db.refresh(conversation)`` —
    an ``await``ed DB read, safe to call on an already-expired object,
    unlike a bare attribute access — INSIDE the savepoint opened below,
    before ``persist_assistant_message`` can dirty the object again. If the
    refresh itself fails, the ``except`` below logs with
    ``conversation_user_id`` still at its ``None`` default rather than
    touching ``conversation`` a second time.
    """
    registry = run_output_files.get()
    if registry is not None and not files and not copy_files and registry.orphans:
        files = registry.take_orphans()
    conversation_user_id: UUID | None = None
    message_id: UUID | None = None
    try:
        async with db.begin_nested():
            await db.refresh(conversation)
            conversation_user_id = conversation.user_id
            message = await persist_assistant_message(
                db, conversation, content, automation_run_id=automation_run_id
            )
            message_id = message.id
    except Exception:
        logger.exception(
            "Failed to deliver message to user %s (automation run %s) — content snippet: %.200s",
            conversation_user_id,
            automation_run_id,
            content,
        )
        return []
    if message_id is None or conversation_user_id is None or not (files or copy_files):
        return []
    # The files go in a savepoint of their own: ``persist_assistant_message``
    # commits, which closes the first one, and the attachment writers commit
    # too (as their last statement). A failure here leaves the message
    # without its files, logged, and never fails the run.
    stored: list[RunFile] = []
    try:
        async with db.begin_nested():
            if files:
                rows = await persist_message_attachments(
                    db,
                    message,
                    [(f.data, f.media_type, f.name) for f in files],
                    conversation_user_id,
                    origin=AttachmentOrigin.SANDBOX_OUTPUT,
                )
                stored = [RunFile(r.id, r.filename or "file") for r in rows]
            else:
                copies = await copy_attachments_to_message(
                    db,
                    attachment_ids=copy_files or [],
                    message_id=message_id,
                    user_id=conversation_user_id,
                )
                await db.commit()
                stored = [RunFile(c.attachment_id, c.filename or "file") for c in copies]
    except Exception:
        stored = []
        logger.exception(
            "Failed to attach files to the message delivered to user %s (automation run %s)",
            conversation_user_id,
            automation_run_id,
        )
    return stored


async def _deliver_webhook(
    db: AsyncSession,
    automation: Automation,
    monitoring_conversation: Conversation,
    content: str,
    *,
    instance_id: UUID,
    step_id: UUID,
    automation_run_id: UUID,
) -> None:
    """POST *content* to the automation's configured outbound delivery
    webhook target, signed per its stored ``auth_type``.

    This is the "must never crash the run" boundary for outbound delivery:
    EVERY failure mode — the sidecar-resolution query itself, a missing
    ``automation_delivery_webhooks`` row, the SSRF guard rejecting the
    target at send time (DNS can change between compose and send — see
    ``backend/automations/delivery_webhook.py``'s docstring), a network
    error, a timeout, or a non-2xx response from the receiver — is caught
    here, logged at WARNING (never re-raised), and followed by a short note
    appended to the MONITORING conversation (never a retry, never a second
    attempt). This mirrors ``_deliver_message``'s own except-and-log
    discipline, but the stakes are higher here: a ``delivery/webhook``
    automation has NO chat conversation of its own, so without this the
    owner would have zero indication that a run happened but delivery
    silently failed. The run's actual result is unaffected — it was already
    recorded in ``monitoring_conversation`` unconditionally, by the ai_step
    branch above, before this function is ever called — and the
    automation's ``status``/``next_run_at`` are left untouched: an outbound
    delivery failure is a delivery-method problem, not a run failure.

    ``step_id`` (migration 0076)
    — the sidecar is keyed to the specific DELIVERY STEP it belongs to,
    not to the automation as a whole: an automation can carry more than one
    ``delivery/webhook`` step, each with its own credential/target URL,
    since ``automation_delivery_webhooks.step_id`` is UNIQUE (a plain
    ``automation_id`` lookup would ``MultipleResultsFound`` on a second such
    step, and would resolve the WRONG credential even with only one match by
    luck). The resolution query (primary + fallback) is now INSIDE this
    function's own try/except, so any lookup surprise — including a stray
    ``MultipleResultsFound`` — degrades to the same WARN-and-skip-delivery
    behaviour as a network failure, never a crashed run.

    A legacy fallback resolves by ``automation_id`` (restricted to
    ``step_id IS NULL`` rows) for any row that predates the step re-key.
    Migration 0076 backfilled ``step_id`` for every pre-existing row at
    migration time, so this path should not fire against a deployment that
    has run that migration — it exists defensively and logs a WARN when it
    does fire, so a surviving legacy row is discoverable rather than silent.

    ``instance_id`` — the primary
    lookup is (instance, step)-keyed (``get_delivery_webhook_by_instance_step``),
    the row's real identity as of migration 0095 — see that migration's
    docstring. Falling through, it falls back to the legacy
    ``automation_id``-scoped legacy lookup — two tiers, oldest data shape
    last. **A THIRD, middle tier existed here earlier** (a plain
    ``step_id`` lookup, restricted to ``instance_id IS NULL`` rows) and was
    DELETED: with ``step_id`` no longer globally unique (a shared
    blueprint's second enabler now mints their own row for the "same"
    ``step_id``), that tier's single-row lookup could raise
    ``MultipleResultsFound`` instead of degrading cleanly to "no sidecar
    found" — removing it, rather than patching it, is what keeps this
    function's fallback chain a strict "each tier is a subset of the next"
    ladder.

    The WHOLE body above is wrapped in a SAVEPOINT (``db.begin_nested()``)
    — the highest-stakes failure mode
    is ``decrypt_delivery_secret`` raising a raw ``DBAPIError`` (e.g.
    ``Wrong key or corrupt data`` after a ``PGCRYPTO_KEY`` rotation left an
    older secret encrypted under a retired key), which aborts the AMBIENT
    transaction, not just this call. Without the savepoint, the ``except``
    below's own call to ``_deliver_message`` would itself be attempted on
    an already-aborted transaction (Postgres refuses even a NEW SAVEPOINT
    there) and fail too, and — worse — the caller (``graph_runner.py``'s
    success path) would then try to close the run on a transaction no
    statement can succeed on any more. The savepoint confines the damage to
    this one delivery attempt: a failure anywhere in the body rolls back
    only to here, leaving the ambient transaction exactly as usable as it
    was before this function was called.

    ``automation_id`` read BEFORE the ``try`` (self-caught bug, found
    empirically while testing the delivery-insert savepoint — see
    ``_deliver_message``'s own matching note for the full "locals only"
    rationale): kept as a local for consistency with the rest of this
    function's "never touch a possibly-expired object again" discipline
    below. A PRIMARY KEY read is not an
    exception to the expiry rule. The rule is simply: a
    savepoint rollback expires every attribute of every object it dirtied,
    PK included; ``automation.id`` reads safely here only because nothing
    in the body above ever mutates ``automation`` itself (only
    ``monitoring_conversation`` is written to, via ``_deliver_message``
    elsewhere), so ``automation`` is never dirtied inside this savepoint
    and a rollback leaves it alone. The non-PK read this bug ACTUALLY
    was — passing ``monitoring_conversation`` on to ``_deliver_message``
    after a savepoint rollback had already expired it (it WAS dirtied,
    by an earlier delivery into the same conversation) — is fixed by the
    explicit ``db.refresh`` in the ``except`` block below, not by a local
    capture (``_deliver_message`` needs the real object, not just its id,
    to write a message against it).
    """
    automation_id = automation.id
    try:
        async with db.begin_nested():
            row = await get_delivery_webhook_by_instance_step(db, instance_id, step_id)

            if row is None:
                # Legacy fallback — see the docstring above. Restricted to
                # step_id IS NULL so it can never collide with (or mask) a
                # second, properly step-keyed row on the same automation.
                row = await get_delivery_webhook_legacy(db, automation.id)
                if row is not None:
                    logger.warning(
                        "Automation %s delivery step %s: resolved its outbound "
                        "delivery webhook credential via the legacy automation_id "
                        "fallback (step_id IS NULL) — this row predates the "
                        "step re-key (migration 0076)",
                        automation.id,
                        step_id,
                    )

            if row is None:
                logger.warning(
                    "Automation %s delivery/webhook step %s reached with no "
                    "automation_delivery_webhooks row — skipping delivery",
                    automation.id,
                    step_id,
                )
                return

            secret = await decrypt_delivery_secret(db, row.encrypted_secret)
            payload = {
                "automation_id": str(automation.id),
                "run_id": str(automation_run_id),
                "result": content,
            }
            await send_delivery_webhook(
                target_url=row.target_url,
                auth_type=row.auth_type,
                secret=secret,
                signature_header=row.signature_header,
                payload=payload,
            )
            logger.info(
                "Automation %s outbound delivery webhook sent (run %s)",
                automation.id,
                automation_run_id,
            )
    except Exception:
        logger.warning(
            "Automation %s outbound delivery webhook failed (run %s) — the result "
            "remains available in the monitoring conversation",
            automation_id,
            automation_run_id,
            exc_info=True,
        )
        # The savepoint's rollback-to-savepoint (triggered on the way into
        # this except block) expired every object in the session, including
        # `monitoring_conversation` — an explicit, properly-awaited refresh
        # is the safe way to make it usable again before handing it to
        # `_deliver_message` (which needs the real object, not just an id).
        # See this function's own docstring / `_deliver_message`'s matching
        # note for the full "locals only" rationale this is the one
        # necessary exception to (a plain local can't stand in for an
        # object another function needs to operate on).
        #
        # The refresh is itself wrapped in its own small savepoint:
        # `db.refresh` issues a real DB
        # statement and can itself fail (e.g. the connection drops), and —
        # exactly like `persist_assistant_message` inside the savepoint
        # above — an unguarded failure here would abort the AMBIENT
        # transaction one level up, escaping this function's own "must
        # never crash the run" boundary from INSIDE its except block. A
        # failed refresh means the owner never sees the "delivery failed"
        # note, but the run itself, and its ambient transaction, survive.
        try:
            async with db.begin_nested():
                await db.refresh(monitoring_conversation)
        except Exception:
            logger.exception(
                "Automation %s: could not refresh monitoring_conversation to "
                "record the outbound delivery webhook failure note (run %s)",
                automation_id,
                automation_run_id,
            )
            return
        await _deliver_message(
            db,
            monitoring_conversation,
            "⚠️ This run's outbound delivery webhook could not be sent — the result "
            "above was recorded, but delivery to your configured URL failed. Check "
            "the target URL and receiver, then try again.",
            automation_run_id=automation_run_id,
        )
