"""Supervisor — the chat turn's dispatcher.

A turn goes to a persona, whose own run (``PersonaSubagent``) answers it
with the tools the persona attaches. The Supervisor's model is called only
when the conversation selects two or more personas and no skill was
invoked — to pick one persona (``route``) or ask which (``clarify``). With
one persona selected, or a skill invoked through the ``/`` picker, no
Supervisor model call is made at all. The premium model never writes the
employee's answer (``answer directly`` and the post-run synthesis are gone).

``synthesise_tool_calls`` (module level) survives for the one case that
still summarises a run's calls: a run stopped early (no final text) — at its
hard tool-call limit, or by the employee at the soft-limit pause — a chat turn, a consult, or an
automation step (``backend/automations/ai_step_dispatch.py``), always on the persona's own
model.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from pydantic import BaseModel, create_model
from pydantic_ai import Agent, ModelRetry, ToolOutput
from pydantic_ai.messages import BinaryContent

from backend.agents._history import HistoryFit
from backend.agents.backups import resolve_system_models
from backend.agents.chain import (
    CHAIN_DONE_SUMMARY,
    ChainRun,
    router_digest,
    step_history,
    step_prompt,
)
from backend.agents.chat_policy import (
    resolve_effective_policy,
    resolve_guard,
    run_policy_guard,
)
from backend.agents.exceptions import RBACDeniedError
from backend.agents.groups.base import (
    CONSULT_RELAY_RULE,
    ConsultTarget,
    PersonaSubagent,
    SubagentRunResult,
    SubagentToolCall,
    resolve_persona_skill_models,
)
from backend.agents.groups.base import (
    call_result_for_prompt as _call_result_for_prompt,
)
from backend.agents.llm import (
    Backup,
    CutOff,
    _aggregate_usage,
    emit_text_chunk,
    release_session_during_retry_waits,
    run_agent_streaming_fallback,
    run_agent_with_retry_fallback,
    watch_cut_off,
)
from backend.agents.resume import (
    CONFIRM_NOT_RUN_SUMMARY,
    TOOL_CONFIRM_APPROVED_DONT_ASK_AGAIN,
    TOOL_CONFIRM_APPROVING,
    ResumeState,
    complete_tool_confirm,
    complete_user_choice,
    turn_gathered,
)
from backend.agents.tool_limits import (
    AskToContinue,
    StopReason,
    ToolCallBudget,
    ToolCallLimits,
    effective_tool_call_limits,
)
from backend.constants import (
    ATTACHMENT_DETAIL_LINE,
    ATTACHMENT_EARLIER_HEADER,
    ATTACHMENT_EARLIER_LINE,
    ATTACHMENT_ROUTING_MARKER,
    ATTACHMENT_SANDBOX_INSTRUCTIONS,
    ATTACHMENT_SANDBOX_LINE,
    ATTACHMENT_TOKEN_FORMAT,
    ATTACHMENT_TOKEN_INSTRUCTIONS,
    ATTACHMENT_UNNAMED_FILENAME,
    CONSULT_PERSONA_TOOL_NAME,
    IMAGE_ATTACHMENT_ROUTING_MARKER,
    MARKDOWN_FORMAT_INSTRUCTION,
    ROUTE_AGENT_PURPOSE,
    ROUTING_TEMPERATURE,
    detail_level_instruction,
)
from backend.conversations.attachments import AttachmentRef
from backend.db.constants import AuditStepStatus, Modality, SystemModelSetting, TraceEventType
from backend.environments.files import human_size
from backend.providers.refusal import classify_model_refusal, log_model_refusal
from backend.providers.registry import resolve_model
from backend.services import _supervisor, tool_ask_grants
from backend.services.tool_confirm_records import confirm_recorded
from backend.services.tool_confirm_records import trace_payload as confirm_trace_payload
from backend.services.user_choices import audit_summary as choice_audit_summary
from backend.services.user_choices import choice_recorded
from backend.services.user_choices import trace_payload as choice_trace_payload
from backend.telemetry.progress import ProgressKind, emit_progress
from backend.telemetry.writer import write_audit_tool_call_step, write_trace_event

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.personas import Persona

logger = logging.getLogger(__name__)


class RouteSelectionError(Exception):
    """Raised when the routing model picks a persona outside the live selection."""


class PersonaSelectionRequiredError(Exception):
    """Raised when a conversation has no selected persona the user can still
    reach — none was selected (``had_selection=False``), or every selected
    persona has since been disconnected from the user or disabled
    (``had_selection=True``) (there is no automatic
    mode across all personas). ``backend/api/chat.py`` refuses such a turn
    before calling the Supervisor; this is the backstop for a selection
    that drops out mid-request."""

    def __init__(self, message: str, *, had_selection: bool) -> None:
        super().__init__(message)
        self.had_selection = had_selection


class SkillNotInvocableError(Exception):
    """The turn invoked a skill (``skill_id``) that no live-selected persona
    of the conversation offers, or that is disabled — ``backend/api/chat.py`` answers
    ``skill_not_invocable``."""


class AttachmentsUnreadableError(Exception):
    """The persona's run could not read the turn's attachments: a tool-less run whose model does
    not declare their modality
    (``by_backup=False``), or whose model failed and whose backup cannot
    read them (``by_backup=True``). There is no Supervisor
    answer to fall back on any more; chat refuses the turn cleanly.
    ``document`` says whether a document (not only images) was attached."""

    def __init__(self, message: str, *, document: bool, by_backup: bool) -> None:
        super().__init__(message)
        self.document = document
        self.by_backup = by_backup


# Re-exported for backwards compatibility with `from backend.agents.supervisor
# import RBACDeniedError`. The canonical definition lives in
# backend/agents/exceptions.py and is SHARED with the Subagent's skill-level
# denial — see that module for why two same-named classes was a live bug.
__all__ = [
    "AttachmentsUnreadableError",
    "PersonaSelectionRequiredError",
    "RBACDeniedError",
    "RouteSelectionError",
    "SkillNotInvocableError",
    "Supervisor",
    "SupervisorResult",
    "synthesise_tool_calls",
]


# Static output type — _Clarify never changes, so isinstance() is stable.
# The route variant is built dynamically per-request via create_model (closed-set enum).


class _Clarify(BaseModel):
    action: Literal["clarify"] = "clarify"
    question: str


class _Done(BaseModel):
    """The next-persona router's other answer: the replies so far cover the request."""

    action: Literal["done"] = "done"


def _build_attachment_marker(
    n_attachments: int,
    has_document: bool,
    attachment_refs: list[AttachmentRef] | None,
) -> str:
    """Build the marker appended to the routing/skill-selection message.

    Always includes the legacy count-only marker (``ATTACHMENT_ROUTING_MARKER``/
    ``IMAGE_ATTACHMENT_ROUTING_MARKER``) as a stable prefix line — existing
    callers/tests substring-match on it. When ``attachment_refs`` is available
    (the normal chat.py path), appends one detail line per attachment (its
    real filename + media type) plus the ``<attachment:N>`` token convention,
    so the subagent can reference real file bytes instead of inventing a file
    path (an observed failure: the model invented report.pdf/csv/xlsx,
    each ENOENT). Without ``attachment_refs`` (e.g. Supervisor.run invoked
    directly with only ``attachments=``, as some existing unit/integration
    tests do), falls back to the legacy count-only marker — routing behaviour
    for those callers is unchanged.

    a SANDBOX-ONLY file of this turn is listed with its size
    and flagged ``[sandbox-only]`` (the model never receives its bytes);
    attachments of EARLIER messages (``earlier_turn``) are listed after them,
    for ``import_attachment``; the convention text then says that sandbox-only
    files can only be used through an execution environment.
    """
    current = [r for r in attachment_refs or [] if not r.earlier_turn]
    earlier = [r for r in attachment_refs or [] if r.earlier_turn]
    count = len(current) if attachment_refs is not None and current else n_attachments
    base = (
        ATTACHMENT_ROUTING_MARKER.format(count)
        if has_document or any(r.sandbox_only for r in current)
        else IMAGE_ATTACHMENT_ROUTING_MARKER.format(count)
    )
    if not attachment_refs:
        return base
    lines: list[str] = [] if not current else [base]
    for ref in current:
        token = ATTACHMENT_TOKEN_FORMAT.format(ref.index)
        name = ref.filename or ATTACHMENT_UNNAMED_FILENAME
        if ref.sandbox_only:
            lines.append(
                ATTACHMENT_SANDBOX_LINE.format(
                    token, name, ref.media_type, human_size(ref.byte_size or 0)
                )
            )
        else:
            lines.append(ATTACHMENT_DETAIL_LINE.format(token, name, ref.media_type))
    if earlier:
        lines.append(ATTACHMENT_EARLIER_HEADER)
        for ref in earlier:
            lines.append(
                ATTACHMENT_EARLIER_LINE.format(
                    ATTACHMENT_TOKEN_FORMAT.format(ref.index),
                    ref.filename or ATTACHMENT_UNNAMED_FILENAME,
                    ref.media_type,
                    human_size(ref.byte_size or 0),
                )
            )
    if any(r.data_available for r in current):
        lines.append(ATTACHMENT_TOKEN_INSTRUCTIONS)
    if earlier or any(r.sandbox_only for r in current):
        lines.append(ATTACHMENT_SANDBOX_INSTRUCTIONS)
    return "\n".join(lines)


def _build_route_model(persona_ids: list[str]) -> type[BaseModel]:
    """Build a per-request ``_RouteToPersona`` model with ``persona_id``
     typed as a closed Literal enum over the live-selected personas' ids
    ."""
    ids = tuple(persona_ids)
    # Literal.__getitem__ with a single-element tuple still requires the tuple form.
    persona_id_type = Literal.__getitem__(ids)  # type: ignore[misc]
    return create_model(
        "_RouteToPersona",
        action=(Literal["route"], "route"),
        persona_id=(persona_id_type, ...),
    )


def _routing_line(persona: Persona) -> str:
    """One routing-prompt line: the persona's id, its name and what the
    Supervisor's LLM reads to choose — ``personas.description``, falling
    back to the name when empty (decided 2026-10-02)."""
    description = (persona.description or "").strip() or persona.name
    return f"- {persona.id} ({persona.name}): {description}"


@dataclass
class SupervisorResult:
    response: str
    # The persona that answered the turn (replaced the legacy `group_id`/`group_name`).
    # `persona_name` feeds the turn-level `audit_tool_calls.skill_group` column.
    persona_id: UUID | None = None
    persona_name: str | None = None
    skill_name: str | None = None
    mcp_server_name: str | None = None
    mcp_server_id: UUID | None = None
    mcp_tool: str | None = None
    arguments: dict | None = None
    tool_result: Any = None
    clarification_request: str | None = None
    next_sequence: int = 0
    usage: dict | None = None
    # Propagated from SubagentRunResult; non-None when tool executed via a relay.
    dispatch_via: str | None = None
    # Set to True when the chat-policy guard blocked the turn.
    policy_blocked: bool = False
    # Set to True by `ai_step_dispatch.py::run_library_skill_step` (the maintainer's
    # decision "deliver, but mark it") when the
    # pinned skill's tool loop made ZERO successful tool calls this turn —
    # detected as `not SubagentRunResult.calls` (the authoritative
    # structural signal; covers both the "model never called it / every
    # attempt failed and it gave up gracefully" shape, where `direct_answer`
    # is also set, AND the cap-exhausted-before-any-success shape, where
    # `direct_answer` stays None — see that dataclass's docstring, which
    # guarantees only "always None when `calls` is non-empty", not the
    # converse). `response` is still delivered — this does NOT
    # change classification (the run stays SUCCESS) — it only tells
    # `_execute_ai_step` to mark the delivered/monitoring text and the
    # audit `response_summary` as ungrounded. Always False for `free_prompt`
    # (out of scope by construction — that helper never touches this field)
    # and for normal chat turns (`Supervisor.run` never sets it either).
    tool_less: bool = False
    # The answer ended on the model's output limit after some text
    # (the partial text is `response`, kept as the answer). The model that
    # wrote it and its output tokens, for the trace and the `response` frame.
    cut_off: CutOff | None = None
    # A chained turn: the router decided no other persona is needed - there is no answer,
    # the step stores no message and the turn ends.
    chain_done: bool = False
    # A chained turn: this answer is complete and another persona MAY still be asked (the
    # admin's cap is not reached and an unused persona remains) - the caller runs the next
    # step, whose router call decides.
    chain_more: bool = False


class Supervisor:
    """The turn dispatcher. Instantiate
    once; call ``run()`` per user turn.

    The Supervisor's MODEL is called only when the conversation selects two
    or more personas and no skill was invoked — and then only to pick one
    persona or ask which (``_route``). It never writes the employee's
    answer: the persona does, in its own run (``PersonaSubagent``)."""

    async def run(self, *, db: AsyncSession, **kwargs: Any) -> SupervisorResult:
        """``_run_turn`` with the turn's session released before every model
        retry wait: routing, the guard, the persona's
        run — none holds a pooled connection "idle in transaction" while it
        waits for a busy model."""
        with release_session_during_retry_waits(db):
            return await self._run_turn(db=db, **kwargs)

    async def _run_turn(
        self,
        *,
        user_id: UUID,
        audit_event_id: UUID,
        sequence: int,
        message: str,
        db: AsyncSession,
        conversation_id: UUID,
        message_history: list[dict] | None = None,
        attachments: list[BinaryContent] | None = None,
        attachment_refs: list[AttachmentRef] | None = None,
        skill_id: UUID | None = None,
        ask_to_continue: AskToContinue | None = None,
        resume: ResumeState | None = None,
        prompt_id: UUID | None = None,
        detail_level: str | None = None,
        chain_cap: int = 1,
        chain: ChainRun | None = None,
        prompt_sequence: int = 0,
    ) -> SupervisorResult:
        """Dispatch one turn to a persona and relay its answer.

        1. The conversation's LIVE selection (``_supervisor.live_selection``
           — connected, enabled, usable personas, in selection order); empty
           raises ``PersonaSelectionRequiredError``.
        2. The chat-policy pre-flight guard (fail-open) — on the guard
           model, else the turn's persona model when one is known, else the
           Supervisor model (``resolve_guard_model``).
        3. Which persona answers:
           - *skill_id* given (the employee invoked a skill, one turn): the
             first live-selected persona offering that enabled skill —
             none raises ``SkillNotInvocableError``; no Supervisor call.
           - one live-selected persona: that persona; no Supervisor call.
           - two or more: ``_route`` on the Supervisor model picks one
             (``route(persona_id)``) or asks which (``clarify``); the pick
             is re-read against a fresh live selection.
        4. ``group_routed`` (the ``routed`` frame) names the persona and
           ``reason`` (``single_persona`` / ``routed`` / ``skill_invoked``).
        5. ``PersonaSubagent(persona, skill_id)`` runs — the persona's
           attached tools (∪ the invoked skill's declared tools), its model
           and prompt; ``consult_persona`` targets are the conversation's
           other live-selected personas.
        6. The run's own final text is the answer, relayed through the
           turn's ``text_chunk`` channel. A run stopped early — at the hard
           tool-call limit, or by the employee at the soft-limit pause — is
           summarised on the PERSONA's model (``synthesise_tool_calls``) —
           the premium model never answers.

        ``resume``: the turn continues a failed attempt of the
        same prompt. It runs as the persona (and invoked skill) that attempt
        ran as — no routing, *skill_id* ignored — which must still be in the
        live selection (``RBACDeniedError`` otherwise), and the persona's run
        replays the attempt's tool calls instead of dispatching them again.
        A ``turn_resumed`` trace row opens the turn.

        Chained turns (``chain_cap`` > 1, two or more live personas, no invoked skill):
        after a persona answers (``SupervisorResult.chain_more``), the caller runs the next
        step with ``chain`` (``ChainRun``: the step number, the earlier answers). A step
        after the first skips the guard (the request was screened), asks the router which
        of the personas that have not answered yet is needed - or ``done`` -
        and runs that persona with the earlier answers as history and one short instruction.
        Each persona's run is held to ITS OWN tool-call limits.

        Tool-call limits: the run is held to the LOWEST hard
        and soft limits across the live selection
        (``effective_tool_call_limits``) — whichever persona answers, an
        invoked skill's included — in one ``ToolCallBudget`` that a consult
        shares. ``ask_to_continue`` is the chat socket's prompt for the
        soft-limit pause; without it (no socket) the soft limit is ignored.

        ``attachments`` (image/document bytes) go to the persona's run,
        which reads them when its model declares their modality
        (``PersonaSubagent.run``); a tool-less run whose model cannot read
        them raises ``AttachmentsUnreadableError``. ``attachment_refs`` name
        each file in the marker appended to the message and are threaded to
        the run for ``<attachment:N>`` substitution at dispatch.

        Raises PersonaSelectionRequiredError, SkillNotInvocableError,
        RBACDeniedError (the routed persona dropped out), RouteSelectionError
        (the model picked an unknown persona), AttachmentsUnreadableError,
        and ValueError when two or more personas need routing and no
        Supervisor model is configured.
        """
        seq = sequence
        usage_acc: list[dict] = []
        early_record = turn_gathered.get()
        if early_record is not None:
            # A failed turn's audit row reads the tokens spent so far.
            early_record.usage_acc = usage_acc

        # --- the conversation's live persona selection (required) ----------------
        selection = await _supervisor.live_selection(db, conversation_id, user_id)
        if not selection:
            raise PersonaSelectionRequiredError(
                f"Conversation {conversation_id} has no selected persona the user can reach",
                had_selection=await _supervisor.has_selection(db, conversation_id),
            )
        if (
            resume is not None
            and chain is not None
            and chain.step >= 1
            and resume.persona_id in chain.used_persona_ids
        ):
            # A checkpoint left by an earlier step (a requeue between two steps): its persona
            # has answered already, so it is not this step's run.
            resume = None
        if resume is not None:
            # The attempt's own skill, whatever the frame says; the first row
            # of the turn marks it as a resume (`retry_eligibility` reads it
            # as an attempt of the prompt, unlike a Continue).
            skill_id = resume.skill_id
            paused_for = resume.pause.kind if resume.pause is not None else None
        # A chained turn: the admin allows more than one persona per turn, the conversation
        # selects more than one, and no skill was invoked. Anything else runs as one persona,
        # exactly as before chaining existed (a stored earlier answer changes nothing).
        chainable = chain_cap > 1 and len(selection) > 1 and skill_id is None
        if not chainable:
            if chain is not None and chain.step >= 1:
                # A later step of a chain that began, run after the turn stopped being
                # chainable (a persona deselected, the cap set to 1) - whichever of the two
                # reads of the selection saw it first: it must not re-answer the whole request
                # as a bubble; the step is closed.
                return SupervisorResult(
                    response=CHAIN_DONE_SUMMARY,
                    chain_done=True,
                    next_sequence=seq,
                    usage=_aggregate_usage(usage_acc),
                )
            chain = None
        step = chain.step if chain is not None else 0
        request_text = message
        base_history = message_history
        if step >= 1 and chain is not None:
            # A later persona of a chained turn reads the employee's request and the earlier
            # answers as history, and one short instruction as the request.
            message = step_prompt(chain.answers)
            message_history = step_history(
                message_history, request_text, chain.answers, prompt_sequence=prompt_sequence
            )
        if resume is not None:
            # A turn paused on an `ask_user` question resumes with
            # that call completed - its result is the employee's answer (or
            # `{declined: true}`) - so the same run goes on from there.
            resume, finished_choice = complete_user_choice(resume)
            # A tool card answered - declined calls are finished, an
            # approved one is run by the persona's loop (`resume.settle`).
            resume, finished_confirm = complete_tool_confirm(resume)
            write_trace_event(
                audit_event_id,
                seq,
                TraceEventType.TURN_RESUMED,
                "supervisor",
                {
                    "calls": len(resume.calls),
                    "persona_id": str(resume.persona_id),
                    **({"paused_for": paused_for} if paused_for is not None else {}),
                },
            )
            seq += 1
            if finished_choice is not None and not await choice_recorded(
                db, conversation_id, finished_choice["call_id"], prompt_id
            ):
                # Once per question: a requeued attempt of the same resume finds
                # the row and writes neither it nor the audit step again. The
                # employee's typed text is recorded as its length only.
                write_trace_event(
                    audit_event_id,
                    seq,
                    TraceEventType.USER_CHOICE,
                    "supervisor",
                    choice_trace_payload(finished_choice, prompt_id),
                )
                seq += 1
                asked = resume.calls[-1]
                write_audit_tool_call_step(
                    audit_event_id,
                    max(resume.calls_made - 1, 0),
                    asked.skill_name,
                    next((p.name for p in selection if p.id == resume.persona_id), ""),
                    asked.mcp_server_name,
                    asked.mcp_tool,
                    AuditStepStatus.SUCCESS,
                    choice_audit_summary(finished_choice),
                    0,
                    arguments=asked.arguments,
                    mcp_server_id=asked.mcp_server_id,
                )
            if (
                finished_confirm is not None
                and finished_confirm["outcome"] == TOOL_CONFIRM_APPROVED_DONT_ASK_AGAIN
                and await tool_ask_grants.grant_from_card(
                    user_id,
                    UUID(finished_confirm["mcp_server_id"]),
                    finished_confirm["tool"],
                    audit_event_id=audit_event_id,
                    sequence=seq,
                )
            ):
                # "Approve and don't ask again": the grant is recorded before the
                # approved call runs (idempotent: a requeued attempt finds it).
                seq += 1
            if finished_confirm is not None and not await confirm_recorded(
                db, conversation_id, finished_confirm["call_id"], prompt_id
            ):
                # Once per card (a requeued attempt of the same resume writes
                # neither the row nor the audit step again). The arguments are
                # recorded as on the tool call itself.
                write_trace_event(
                    audit_event_id,
                    seq,
                    TraceEventType.TOOL_CONFIRM,
                    "supervisor",
                    confirm_trace_payload(finished_confirm, prompt_id),
                )
                seq += 1
                if finished_confirm["outcome"] not in TOOL_CONFIRM_APPROVING:
                    # An approved call writes its own step when it runs; a card
                    # that was declined or expired leaves its step here.
                    write_audit_tool_call_step(
                        audit_event_id,
                        max(resume.calls_made - 1, 0),
                        None,
                        next((p.name for p in selection if p.id == resume.persona_id), ""),
                        finished_confirm["server"],
                        finished_confirm["tool"],
                        AuditStepStatus.ERROR,
                        CONFIRM_NOT_RUN_SUMMARY[finished_confirm["outcome"]],
                        0,
                        arguments=finished_confirm["arguments"],
                        mcp_server_id=UUID(finished_confirm["mcp_server_id"]),
                    )
            if resume.pause is not None and resume.pause.kind == "tool_limit":
                # The soft-limit question's outcome, now
                # that the employee has answered it (the pausing attempt wrote
                # `turn_paused`).
                write_trace_event(
                    audit_event_id,
                    seq,
                    TraceEventType.TOOL_LIMIT_PAUSED,
                    "supervisor",
                    {
                        "calls_made": resume.pause.calls_made,
                        "soft_limit": resume.pause.soft_limit,
                        "hard_limit": resume.pause.hard_limit,
                        "outcome": resume.pause_answer or "continue",
                    },
                )
                seq += 1

        # An invoked skill's offering personas — read once, before the guard
        # (it names the turn's persona model), refused only after it.
        offering = (
            await _supervisor.offers_for_personas(
                db, user_id, [p.id for p in selection], skill_id=skill_id
            )
            if skill_id is not None
            else []
        )

        # --- chat-policy guard (pre-flight, before any dispatch) ------------------
        # Resolve the effective policy; skip entirely when disabled or both
        # lists are blank. Guard model (`resolve_guard_model`):
        # The `guard` list, else the turn's persona model when
        # one is already known — one selected persona, or an invoked skill
        # (its model override, else its offering persona's model) — else
        # the Supervisor model (two or more personas: the routing call runs
        # on it anyway). So a single-persona turn never calls the premium
        # model. Nothing resolvable or any guard failure -> WARN + proceed
        # (fail-open).
        # A later step of a chained turn skips it: the request was screened at the first. A
        # retried, continued or resumed step is not that step - it screens the request again.
        screened = step >= 1 and chain is not None and chain.fresh
        effective_policy = None if screened else await resolve_effective_policy(user_id, db)
        if effective_policy is not None:
            guard_persona_row: Persona | None = None
            guard_skill_row: Any = None
            if offering:
                guard_skill_row, guard_persona_row = offering[0]
            elif len(selection) == 1:
                # Whatever `skill_id` says: a skill no selected persona
                # offers (a stale `/` picker) is refused after the guard,
                # and the one persona's model is still the turn's model.
                guard_persona_row = selection[0]
            # On the persona's model the guard walks that run's list (one list per setting,
            # the skill's list when it has one, else the
            # persona's).
            guard_model, guard_backups = await resolve_guard(
                db, None, persona=guard_persona_row, skill=guard_skill_row
            )
            guard_seq = [seq]
            verdict = None
            try:
                if guard_model is None:
                    raise ValueError("No guard model could be resolved")
                verdict = await run_policy_guard(
                    request_text,
                    effective_policy,
                    guard_model,
                    audit_event_id=audit_event_id,
                    seq=guard_seq,
                    usage_out=usage_acc,
                    backups=guard_backups,
                )
            except Exception as guard_exc:
                refusal = classify_model_refusal(guard_exc)
                if refusal is None:
                    logger.warning(
                        "Chat-policy guard failed for user %s — proceeding as allowed (fail-open)",
                        user_id,
                        exc_info=True,
                    )
                else:
                    # The guard's provider refused — a one-line
                    # cause, no traceback.
                    log_model_refusal(
                        logger,
                        f"Chat-policy guard for user {user_id} (proceeding as allowed, fail-open)",
                        guard_exc,
                        refusal,
                    )
            # A failed guard still wrote its rows (a retry, the step's
            # `llm_step_models`) — the turn's next row follows them.
            seq = guard_seq[0]
            if verdict is not None and not verdict.allowed:
                write_trace_event(
                    audit_event_id,
                    seq,
                    TraceEventType.POLICY_BLOCKED,
                    "supervisor",
                    {"reason": verdict.reason},
                )
                seq += 1
                return SupervisorResult(
                    response=effective_policy.refusal_message,
                    next_sequence=seq,
                    usage=_aggregate_usage(usage_acc),
                    policy_blocked=True,
                )

        # --- the message the run reads (attachment marker appended) --------------
        # The marker names each attached file and the `<attachment:N>`
        # token convention; the bytes themselves go to the run
        # separately (`attachments`).
        if attachments or attachment_refs:
            from backend.conversations.attachments import modality_for_media_type

            has_document = any(
                modality_for_media_type(a.media_type) == Modality.DOCUMENT
                for a in attachments or []
            )
            marker = _build_attachment_marker(len(attachments or []), has_document, attachment_refs)
            run_message = f"{message}\n\n{marker}"
        else:
            has_document = False
            run_message = message

        # --- which persona answers -------------------------------------------------
        reason: str
        if resume is not None:
            # No routing: the attempt's persona, if the employee still reaches it.
            resumed_persona = next((p for p in selection if p.id == resume.persona_id), None)
            if resumed_persona is None or (
                skill_id is not None
                and not any(p.id == resumed_persona.id for _skill, p in offering)
            ):
                write_trace_event(
                    audit_event_id,
                    seq,
                    TraceEventType.RBAC_DENIED,
                    "supervisor",
                    {"persona_name": resumed_persona.name if resumed_persona else None},
                )
                seq += 1
                raise RBACDeniedError(
                    "The persona of the failed attempt is no longer selectable for this user",
                    persona_name=resumed_persona.name if resumed_persona else None,
                )
            persona = resumed_persona
            reason = (
                "skill_invoked"
                if skill_id is not None
                else "chained"
                if step >= 1
                else "single_persona"
                if len(selection) == 1
                else "routed"
            )
        elif step >= 1 and chain is not None and skill_id is None:
            chosen, seq = await self._next_persona(
                selection,
                chain,
                request_text,
                db=db,
                message_history=base_history or [],
                conversation_id=conversation_id,
                user_id=user_id,
                audit_event_id=audit_event_id,
                seq=seq,
                usage_out=usage_acc,
            )
            if chosen is None:
                return SupervisorResult(
                    response=CHAIN_DONE_SUMMARY,
                    chain_done=True,
                    next_sequence=seq,
                    usage=_aggregate_usage(usage_acc),
                )
            persona = chosen
            reason = "chained"
        elif skill_id is not None:
            if not offering:
                raise SkillNotInvocableError(
                    f"No live-selected persona of conversation {conversation_id} offers "
                    f"an enabled skill {skill_id}"
                )
            persona = offering[0][1]
            reason = "skill_invoked"
        elif len(selection) == 1:
            persona = selection[0]
            reason = "single_persona"
        else:
            persona_or_clarify = await self._pick_persona(
                selection,
                run_message,
                db=db,
                message_history=message_history or [],
                audit_event_id=audit_event_id,
                seq=seq,
                usage_out=usage_acc,
            )
            seq = persona_or_clarify[1]
            picked = persona_or_clarify[0]
            if isinstance(picked, _Clarify):
                write_trace_event(
                    audit_event_id,
                    seq,
                    TraceEventType.CLARIFICATION_REQUESTED,
                    "supervisor",
                    {"question": picked.question},
                )
                seq += 1
                return SupervisorResult(
                    response=picked.question,
                    clarification_request=picked.question,
                    next_sequence=seq,
                    usage=_aggregate_usage(usage_acc),
                )
            # --- gate: the picked persona is still live (fresh read) --------------
            # The selection was read before the routing call; the connection
            # or the persona's enabled flag can change while it runs.
            live = await _supervisor.live_selection(db, conversation_id, user_id)
            fresh = next((p for p in live if p.id == picked.id), None)
            if fresh is None:
                write_trace_event(
                    audit_event_id,
                    seq,
                    TraceEventType.RBAC_DENIED,
                    "supervisor",
                    {"persona_name": picked.name},
                )
                seq += 1
                raise RBACDeniedError(
                    f"Persona {picked.name!r} is no longer selectable for this user",
                    persona_name=picked.name,
                )
            persona = fresh
            reason = "routed"

        if chain is not None:
            # Where the step's own writers (an error reply) read the persona of the step.
            chain.picked_persona_id = persona.id
        write_trace_event(
            audit_event_id,
            seq,
            TraceEventType.RBAC_CHECK,
            "supervisor",
            {"persona_name": persona.name, "granted": True},
        )
        seq += 1

        # --- emit group_routed (the event type keeps its legacy name) ------------
        # The `routed` WS frame built from this payload is streamed
        # regardless of detailed-view mode and carries the persona's display
        # fields only (`backend/api/chat.py::_send_trace_frame`); the invoked
        # skill's id stays on this (gated) trace row.
        routed_payload: dict[str, Any] = {
            "persona_id": str(persona.id),
            "persona_name": persona.name,
            "persona_icon_url": persona.icon_url,
            "reason": reason,
        }
        if skill_id is not None:
            routed_payload["skill_id"] = str(skill_id)
        if step >= 1:
            routed_payload["chain_step"] = step
        write_trace_event(
            audit_event_id, seq, TraceEventType.GROUP_ROUTED, "supervisor", routed_payload
        )
        seq += 1

        # --- consult targets: the conversation's other live personas -------------
        consultable = tuple(
            ConsultTarget(
                persona_id=other.id,
                persona_name=other.name,
                description=(other.description or "").strip() or other.name,
            )
            for other in selection
            if other.id != persona.id
        )

        # --- the answer's tool-call budget ---------------------------
        # The lowest limits across the conversation's live selection, one
        # budget for the persona's run and any consult it makes.
        # A chained turn (two or more personas answer in turn) gives each persona's step the
        # limits of THAT persona; a turn answered by one persona is held to the lowest across
        # the selection, as it always was.
        budget = ToolCallBudget(
            effective_tool_call_limits(
                ToolCallLimits(
                    hard=p.tool_call_hard_limit,
                    soft=p.tool_call_soft_limit,
                    failure_limit=p.tool_failure_retry_limit,
                )
                for p in ([persona] if chainable else selection)
            ),
            ask=ask_to_continue,
        )
        if resume is not None and (resume.budget_asked or resume.pause_answer is not None):
            # The soft limit's question was already put to
            # the employee (a resume after a Continue, or after a pause for the
            # desktop that follows one): never asked twice for one answer. The
            # hard limit still holds.
            budget.asked = True
        if resume is not None:
            # A service whose target refused the employee's credential
            # earlier in this answer stays refused after a pause.
            budget.rejected_services.update(resume.rejected_services)

        # --- the persona's run -----------------------------------------------------
        # a failure from here on keeps the persona and skill the
        # turn ran as, for a resume (the run adds the calls it gathers).
        turn_record = turn_gathered.get()
        if turn_record is not None:
            turn_record.persona_id = persona.id
            turn_record.skill_id = skill_id
            turn_record.budget = budget
            turn_record.choices = list(resume.choices) if resume is not None else []
        subagent = PersonaSubagent(persona.id, skill_id, detail_level)
        # The persona's final answer reports an output-limit
        # cut-off here (a nested consult has its own watch).
        with watch_cut_off() as cut_off_watch:
            subagent_result: SubagentRunResult = await subagent.run(
                user_id=user_id,
                audit_event_id=audit_event_id,
                sequence=seq,
                message=run_message,
                db=db,
                message_history=message_history,
                usage_out=usage_acc,
                attachment_refs=attachment_refs,
                attachments=attachments or None,
                consultable=consultable,
                budget=budget,
                resume=resume,
            )
        seq = subagent_result.next_sequence

        if subagent_result.attachments_unsupported:
            raise AttachmentsUnreadableError(
                f"Persona {persona.name!r}'s model cannot read the attached file(s)",
                document=has_document,
                by_backup=subagent_result.attachments_unsupported_by_backup,
            )

        # A tool-less PERSONAL skill's run screens the
        # message together with the employee's note — blocked, no model
        # call was made; surface it like the pre-flight.
        if subagent_result.policy_refusal is not None:
            return SupervisorResult(
                response=subagent_result.policy_refusal,
                persona_id=persona.id,
                persona_name=persona.name,
                next_sequence=seq,
                usage=_aggregate_usage(usage_acc),
                policy_blocked=True,
            )

        answer = subagent_result.direct_answer or subagent_result.final_text
        source = "persona_answer"
        if answer is None:
            # --- stopped early: no final text exists -------------------------
            # Summarised on the PERSONA's model (never the premium model),
            # with whatever calls completed and the `stopped_early` note, so
            # the answer honestly says the request was not finished. At the
            # hard limit the row names the effective N; a stop
            # at the soft-limit pause already has its `tool_limit_paused` row.
            stopped_by: StopReason = subagent_result.stopped_by or "limit"
            if stopped_by == "limit":
                write_trace_event(
                    audit_event_id,
                    seq,
                    TraceEventType.STEP_LIMIT_REACHED,
                    "supervisor",
                    {
                        "completed_calls": len(subagent_result.calls),
                        "cap": subagent_result.tool_call_limit,
                    },
                )
                seq += 1
            skill = await _supervisor.get_skill(db, skill_id) if skill_id is not None else None
            model, backups, _mid = await resolve_persona_skill_models(db, persona, skill)
            seq_ref = [seq]
            with watch_cut_off() as cut_off_watch:
                answer = await synthesise_tool_calls(
                    model,
                    message,
                    subagent_result.calls,
                    failed_calls=subagent_result.failed_calls,
                    stopped_early=True,
                    stopped_by=stopped_by,
                    detail_level=detail_level,
                    message_history=message_history or [],
                    audit_event_id=audit_event_id,
                    seq=seq_ref,
                    backups=backups,
                    usage_out=usage_acc,
                    actor="subagent",
                )
            seq = seq_ref[0]
            source = "persona_step_limit_summary"
        elif not subagent_result.answer_streamed:
            # The persona's own answer normally reached the client as it was
            # written (FinalTextStreamer). Where it could not stream — a model
            # with no streamed request — it is relayed here as one chunk.
            await emit_text_chunk(answer)

        write_trace_event(
            audit_event_id,
            seq,
            TraceEventType.RESPONSE_SYNTHESIZED,
            "subagent",
            {"response_length": len(answer), "source": source},
        )
        seq += 1

        return SupervisorResult(
            response=answer,
            persona_id=persona.id,
            persona_name=persona.name,
            skill_name=subagent_result.skill_name,
            mcp_server_name=subagent_result.mcp_server_name,
            mcp_server_id=subagent_result.mcp_server_id,
            mcp_tool=subagent_result.mcp_tool,
            arguments=subagent_result.arguments,
            tool_result=subagent_result.tool_result,
            next_sequence=seq,
            usage=_aggregate_usage(usage_acc),
            dispatch_via=subagent_result.dispatch_via,
            cut_off=cut_off_watch.info,
            chain_more=(
                chainable
                and cut_off_watch.info is None
                and step + 1 < chain_cap
                and any(
                    p.id not in ((chain.used_persona_ids if chain else frozenset()) | {persona.id})
                    for p in selection
                )
            ),
        )

    # ---------------------------------------------------------------------------
    # Private helpers
    # ---------------------------------------------------------------------------

    async def _next_persona(
        self,
        selection: list[Persona],
        chain: ChainRun,
        request: str,
        *,
        db: AsyncSession,
        message_history: list,
        conversation_id: UUID,
        user_id: UUID,
        audit_event_id: UUID,
        seq: int,
        usage_out: list[dict],
    ) -> tuple[Persona | None, int]:
        """Which persona answers a later step of a chained turn, or ``None``: the turn is done.

        The candidates are the live-selected personas that have not answered yet. A Retry of
        a failed step runs the persona that step had routed to, when it is still a candidate
        (no router call); otherwise the router picks one of them or says it is done. The pick
        is re-read against a fresh live selection: a persona disconnected or disabled while
        the router ran does not run - the turn ends with the answers already written."""
        used = chain.used_persona_ids
        candidates = [p for p in selection if p.id not in used]
        if not candidates:
            return None, seq
        forced = (
            next((p for p in candidates if p.id == chain.forced_persona_id), None)
            if chain.forced_persona_id is not None
            else None
        )
        if forced is not None:
            return forced, seq
        resolved = await resolve_system_models(
            db, SystemModelSetting.SUPERVISOR, resolve=resolve_model
        )
        if resolved is None:
            raise ValueError("Supervisor model is not configured in system_config")
        seq_ref = [seq]
        await emit_progress(ProgressKind.ROUTING_NEXT)
        decision = await self._route_next(
            resolved.model,
            request,
            candidates,
            chain,
            message_history=message_history,
            audit_event_id=audit_event_id,
            seq=seq_ref,
            backups=resolved.backups,
            usage_out=usage_out,
        )
        seq = seq_ref[0]
        picked_id = getattr(decision, "persona_id", None)
        picked = next((p for p in candidates if str(p.id) == picked_id), None)
        if isinstance(decision, _Done) or picked is None:
            return None, seq
        live = await _supervisor.live_selection(db, conversation_id, user_id)
        if not any(p.id == picked.id for p in live):
            write_trace_event(
                audit_event_id,
                seq,
                TraceEventType.RBAC_DENIED,
                "supervisor",
                {"persona_name": picked.name},
            )
            return None, seq + 1
        return next(p for p in live if p.id == picked.id), seq

    async def _route_next(
        self,
        model: Any,
        request: str,
        candidates: list[Persona],
        chain: ChainRun,
        *,
        message_history: list,
        audit_event_id: UUID,
        seq: list[int],
        backups: Sequence[Backup] = (),
        usage_out: list[dict] | None = None,
    ) -> Any:
        """After a persona answered: pick the ONE remaining persona the request still needs, or
        say it is done. A ``_Done`` or a route-model instance."""
        personas_desc = "\n".join(_routing_line(p) for p in candidates)
        system_prompt = (
            "You are a routing assistant. Several personas take part in this conversation; "
            "each answers in its own voice with its own tools. One or more of them have "
            "already answered the user's request (their answers are in the message). "
            "Decide whether the request still needs another persona to be finished. Do "
            "exactly one of:\n"
            "  1. Route to the ONE remaining persona whose description covers what is still "
            "missing, or\n"
            "  2. Say you are done: the answers so far cover the request.\n\n"
            "Prefer done unless a remaining persona clearly has something to add. Never route "
            "to a persona to repeat, rephrase or review an earlier answer.\n\n"
            "Personas that have not answered yet (id (name): description):\n"
            f"{personas_desc}"
        )
        persona_ids = [str(p.id) for p in candidates]
        RouteModel = _build_route_model(persona_ids)
        agent: Agent[None, Any] = Agent(
            model,
            output_type=[
                ToolOutput(RouteModel, name="route", strict=True),
                ToolOutput(_Done, name="done"),
            ],
            instructions=system_prompt,
            retries=2,
            model_settings={"temperature": ROUTING_TEMPERATURE},
        )
        allowed = frozenset(persona_ids)

        @agent.output_validator
        async def _validate_next(ctx: Any, output: Any) -> Any:
            if isinstance(output, _Done):
                return output
            persona_id = getattr(output, "persona_id", None)
            if persona_id not in allowed:
                raise ModelRetry(
                    f"Unknown persona {persona_id!r}. Pick exactly one of: {sorted(allowed)}"
                )
            return output

        run_result = await run_agent_with_retry_fallback(
            agent,
            f"The user's request:\n{request}\n\nAnswers so far:\n{router_digest(chain.answers)}",
            backups=backups,
            history_fit=HistoryFit(message_history, kind="routing"),
            audit_event_id=audit_event_id,
            seq=seq,
            agent_purpose=ROUTE_AGENT_PURPOSE,
            usage_out=usage_out,
        )
        return run_result.output

    async def _pick_persona(
        self,
        selection: list[Persona],
        message: str,
        *,
        db: AsyncSession,
        message_history: list,
        audit_event_id: UUID,
        seq: int,
        usage_out: list[dict],
    ) -> tuple[Persona | _Clarify, int]:
        """The multi-persona path's one Supervisor call: load the Supervisor
        model (and its backup), then ``_route``. Returns the picked persona
        (or the clarification) and the next trace sequence."""
        # The Supervisor setting is one list — the run starts on
        # its first usable model and the rest are the backups.
        resolved = await resolve_system_models(
            db, SystemModelSetting.SUPERVISOR, resolve=resolve_model
        )
        if resolved is None:
            raise ValueError("Supervisor model is not configured in system_config")
        model, backups = resolved.model, resolved.backups
        seq_ref = [seq]
        await emit_progress(ProgressKind.ROUTING)
        routing = await self._route(
            model,
            message,
            selection,
            message_history=message_history,
            audit_event_id=audit_event_id,
            seq=seq_ref,
            backups=backups,
            usage_out=usage_out,
        )
        if isinstance(routing, _Clarify):
            return routing, seq_ref[0]
        by_id = {str(p.id): p for p in selection}
        picked = by_id.get(getattr(routing, "persona_id", None) or "")
        if picked is None:
            raise RouteSelectionError(
                f"Model selected unknown persona {getattr(routing, 'persona_id', None)!r} "
                f"(available: {sorted(by_id)})"
            )
        return picked, seq_ref[0]

    async def _route(
        self,
        model: Any,
        message: str,
        selection: list[Persona],
        *,
        message_history: list,
        audit_event_id: UUID,
        seq: list[int],
        backups: Sequence[Backup] = (),
        usage_out: list[dict] | None = None,
    ) -> Any:
        """Pick ONE persona for the turn, or ask which. Returns a
        ``_Clarify`` or a route-model instance.

        The route variant is a dynamically-created model with
        ``persona_id`` typed as a closed Literal enum over the live
        selection's ids — the LLM cannot emit a persona outside it. Each
        persona is described by ``personas.description`` (fallback: its
        name), in selection order. There is no "answer directly" output:
        a persona always answers.
        """
        personas_desc = "\n".join(_routing_line(p) for p in selection)
        system_prompt = (
            "You are a routing assistant. Several personas take part in this conversation; "
            "each answers in its own voice with its own tools. Given the user's message, do "
            "exactly one of:\n"
            "  1. Route the message to the ONE persona whose description best covers it, or\n"
            "  2. Ask a clarifying question when it is genuinely unclear which persona "
            "should answer.\n\n"
            "Prefer routing: ask only when the message could reasonably go to more than "
            "one persona and the choice matters. When the user's message contains a note "
            'such as "[The user attached N image(s).]", a file IS already attached — never '
            "ask for it.\n\n"
            f"Personas (id (name): description):\n{personas_desc}"
        )
        persona_ids = [str(p.id) for p in selection]
        RouteModel = _build_route_model(persona_ids)
        output_type: list[Any] = [
            ToolOutput(RouteModel, name="route", strict=True),
            ToolOutput(_Clarify, name="clarify"),
        ]
        agent: Agent[None, Any] = Agent(
            model,
            output_type=output_type,
            instructions=system_prompt,
            retries=2,
            model_settings={"temperature": ROUTING_TEMPERATURE},
        )
        allowed = frozenset(persona_ids)

        @agent.output_validator
        async def _validate_route(ctx: Any, output: Any) -> Any:
            if isinstance(output, _Clarify):
                return output
            # Route variant — defensive guard (enum should prevent this)
            persona_id = getattr(output, "persona_id", None)
            if persona_id not in allowed:
                raise ModelRetry(
                    f"Unknown persona {persona_id!r}. Pick exactly one of: {sorted(allowed)}"
                )
            return output

        run_result = await run_agent_with_retry_fallback(
            agent,
            message,
            backups=backups,
            history_fit=HistoryFit(message_history, kind="routing"),
            audit_event_id=audit_event_id,
            seq=seq,
            agent_purpose=ROUTE_AGENT_PURPOSE,
            usage_out=usage_out,
        )
        return run_result.output


# Why the turn stopped early, as the summary's prompt says it.
_STOPPED_EARLY_NOTE_TAIL = (
    "Tell the user honestly that the request was not fully completed, and "
    "summarise only what was actually accomplished above."
)
_STOPPED_EARLY_NOTES: dict[str, str] = {
    "limit": "this turn was stopped after reaching the maximum number of steps before "
    f"it could fully finish. {_STOPPED_EARLY_NOTE_TAIL}",
    "stop": "the user chose to stop this turn's tool calls before it could fully "
    f"finish. {_STOPPED_EARLY_NOTE_TAIL}",
    "timeout": "this turn's tool calls were stopped when the user did not answer whether "
    f"to continue, before it could fully finish. {_STOPPED_EARLY_NOTE_TAIL}",
}


async def synthesise_tool_calls(
    model: Any,
    original_message: str,
    calls: list[SubagentToolCall],
    *,
    failed_calls: list[dict[str, Any]] | None = None,
    stopped_early: bool = False,
    stopped_by: StopReason = "limit",
    attachments: list[BinaryContent] | None = None,
    fallback_attachments: list[BinaryContent] | None = None,
    message_history: list,
    audit_event_id: UUID,
    seq: list[int],
    backups: Sequence[Backup] = (),
    usage_out: list[dict] | None = None,
    actor: str = "supervisor",
    detail_level: str | None = None,
) -> str:
    """Synthesise the final response from every tool call made this turn.

    ``calls`` is the FULL ordered list of successful calls
    (``SubagentRunResult.calls`` / ``SubagentToolCall``) — a multi-step turn
    must be grounded in everything that happened, not just the last call
    (the legacy bug: only ``tool_result`` from the last call was ever
    passed here, silently discarding earlier results). Each call's result
    is passed through ``call_result_for_prompt`` individually (the version the
    model was sent, when it was cut) so large
    binary blobs (tool-returned images, etc.) never leak into the prompt.

    ``failed_calls`` (optional) lists attempts that failed and were
    retried this turn — each rendered explicitly as FAILED with its
    sanitized error, so the model cannot paper over a real failure with a
    confident-sounding answer (the "honest failure synthesis" invariant;
    otherwise a model can read an attached PDF directly and report its
    contents as though a failed import had actually succeeded).

    ``stopped_early`` (optional) notes that the turn was cut off before it
    could fully finish — the answer must tell the user that plainly rather
    than presenting partial results as complete. ``stopped_by``
    says why: ``limit`` (the hard tool-call limit), ``stop`` (the user chose
    to stop at the soft-limit pause) or ``timeout`` (they did not answer it).

    Module-level — it was
    ``Supervisor._synthesise``, the Supervisor's own answering call, which
    Removed: a persona answers its own turns. Its callers run it on a
    NON-Supervisor model, only for a run stopped at
    its tool-call limit (or stopped at the soft-limit pause): a
    chat turn (the persona's model), a
    stopped-early consult (the target persona's model) and an automation
    step (``ai_step_dispatch._persona_answer``, the run persona's model —
     the Supervisor model never writes an
    automation step's output). ``actor`` is forwarded to the trace writer so each caller
    attributes its trace rows (``automation`` / ``subagent``).

    ``backups``: the run's expanded backup list, walked
    by ``run_agent_streaming_fallback``. ``fallback_attachments``: what a backup may be sent if the
    primary fails — it replaces ``attachments`` for a backup's call (``None`` = the same); a backup
    that cannot read the user's attachment(s) arrives skipped
    (``attachments_unreadable``) and is never called.
    """
    system_prompt = (
        "You are a helpful assistant. "
        "Write a clear and concise answer to the user's question using the tool call "
        "result(s) below. "
        "Do not mention internal tool names or system details. "
        "You have NO tools and cannot generate images, run code, browse, or take any "
        "action. Any tool call has already run; its result, including any image it "
        "returned, is already shown to the user. Do not try to re-run or regenerate "
        "anything. "
        "IMPORTANT: If a tool call below is marked FAILED, that action did NOT happen — "
        "never claim it succeeded, and never use an attached file's contents or your own "
        "general knowledge to guess, infer, or fabricate what the result would have been. "
        "State plainly that it failed. If some calls succeeded and others failed, report "
        "the successes accurately and be explicit about what did not complete. "
        'Never write a tool/function call, raw JSON, or fields like "action", '
        '"action_input", or "thought" as text; use a code block only for actual code '
        "or data the answer needs."
    )
    # I6 — see `CONSULT_RELAY_RULE`. Added only
    # when the turn actually consulted someone.
    if any(c.skill_name == CONSULT_PERSONA_TOOL_NAME for c in calls):
        system_prompt += f" {CONSULT_RELAY_RULE}"
    # The reader's detail level (nothing when unset), then the one fixed formatting rule,
    # which closes the prompt, after the consult relay rule when that is present.
    if detail_instruction := detail_level_instruction(detail_level):
        system_prompt += f" {detail_instruction}"
    system_prompt += f" {MARKDOWN_FORMAT_INSTRUCTION}"
    if calls:
        rendered = "\n\n".join(
            f"Call {i + 1} ({c.skill_name or c.mcp_tool}) — SUCCESS\n"
            f"Arguments: {c.arguments}\n"
            f"Result: {_call_result_for_prompt(c)}"
            for i, c in enumerate(calls)
        )
    else:
        rendered = "(no tool call succeeded)"
    if failed_calls:
        rendered_failed = "\n".join(
            f"- {f.get('skill_name') or f.get('mcp_tool') or 'unknown'}: "
            f"FAILED — {f.get('error', 'unknown error')}"
            for f in failed_calls
        )
        rendered = f"{rendered}\n\nFailed tool call attempt(s):\n{rendered_failed}"
    if stopped_early:
        rendered = f"{rendered}\n\nNote: {_STOPPED_EARLY_NOTES[stopped_by]}"
    text_prompt = f"User question: {original_message}\n\nTool call(s):\n{rendered}"
    # Include image attachments alongside the text prompt if present.
    # Image modality capability gate lives in backend/api/chat.py (before persistence).
    if attachments:
        user_prompt: str | list[str | BinaryContent] = [text_prompt, *attachments]
    else:
        user_prompt = text_prompt
    fallback_prompt: str | list[str | BinaryContent] | None = None
    if fallback_attachments is not None:
        fallback_prompt = (
            [text_prompt, *fallback_attachments] if fallback_attachments else text_prompt
        )
    agent: Agent[None, str] = Agent(model, output_type=str, instructions=system_prompt)
    return await run_agent_streaming_fallback(
        agent,
        user_prompt,
        backups=backups,
        fallback_input=fallback_prompt,
        history_fit=HistoryFit(message_history, kind="synthesis"),
        audit_event_id=audit_event_id,
        seq=seq,
        actor=actor,
        agent_purpose="synthesise",
        usage_out=usage_out,
    )
