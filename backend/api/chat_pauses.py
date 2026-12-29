"""Waking up and stopping PAUSED chat turns.

A paused turn holds no task: the database row says what it waits for
(``backend.services.paused_turns``). This module is what the chat endpoint does
about one, none of it tied to a socket or a turn:

- ``paused_frames`` - what a client that reloads, reconnects or opens the
  conversation from another device is told: the ``turn_state`` frame saying
  ``paused`` and why, and the stored soft-limit question;
- ``answer_paused_question`` - the employee's Continue / Stop here: the first
  answer atomically claims the turn, which is then started as a NEW ATTEMPT of
  the same prompt (``resume_paused`` in the frame the turn body gets);
- ``resume_desktop_paused_turns`` - the user's desktop connected: every turn
  waiting for it is claimed and started the same way;
- ``stop_paused_turn`` - Stop, or a new prompt: the paused turn ends as a Stop
  between calls (error ``stopped``, Continue and Retry).

A resumed attempt goes through the runner's queue like any start (``queued``,
then ``running``), under the slot cap and the per-user limit.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

from backend.agents.groups.base import last_substantive_call
from backend.agents.resume import (
    TOOL_CONFIRM_STOPPED,
    PauseInfo,
    choice_secret_out,
    tool_confirm_record,
)
from backend.agents.resume import storable as resume_storable
from backend.api import relay_bus
from backend.api.relay_registry import relay_registry
from backend.api.schemas.chat import error_retryable
from backend.constants import (
    TOOL_CONFIRM_STOPPED_TRACE_SEQUENCE,
    TURN_ERROR_TRACE_SEQUENCE,
    TURN_STOPPED_DETAIL,
)
from backend.constants import TURN_STOPPED_TRACE_SEQUENCE as _STOPPED_SEQ
from backend.db.constants import (
    AuditStatus,
    AuditStepStatus,
    ConversationActivity,
    TraceEventType,
    TurnWaitReason,
)
from backend.schemas.conversations import SecretItemOut
from backend.services import message_secrets
from backend.services._conversations_persistence import (
    load_conversation_owned_by,
    persist_assistant_message,
)
from backend.services._session import session
from backend.services.active_turns import LiveTurn
from backend.services.actor import Actor
from backend.services.environment_files import adopt_pending_delivered_files
from backend.services.failed_turn_audit import describe_failed_turn
from backend.services.paused_turns import (
    EndedPause,
    PausedTurn,
    answer_paused_turn,
    answer_tool_confirm,
    answer_user_choice,
    claim_desktop_paused_turns,
    end_dead_turn,
    end_paused_turn,
    read_paused_turn,
)
from backend.services.tool_confirm_records import trace_payload as confirm_trace_payload
from backend.services.turn_queue import end_queued_turn
from backend.telemetry.writer import (
    write_audit_event,
    write_audit_tool_call_step,
    write_trace_event,
)
from backend.turns import FrameSubscriber, TurnRunner, TurnSnapshot
from backend.turns.frames import activity_frame
from backend.turns.queue_events import queue_resumed_turn
from backend.turns.runner import WaitReason

logger = logging.getLogger(__name__)


class NullSubscriber:
    """A subscriber that takes frames and drops them: the origin of a turn no
    socket sent (the desktop connecting resumes a conversation the desktop may
    not be showing). Whoever WATCHES the conversation still receives them."""

    async def send(self, frame: dict[str, Any]) -> None:
        return None


#: Keys only the server sets on a turn frame: a client frame carrying them is
#: stripped before it starts a turn. (The queue carries a paused turn's
#: resume in the database, not in a frame; the keys stay stripped.)
SERVER_ONLY_FRAME_KEYS = ("resume_paused", "paused_turn_id", "run_queued")


def client_turn_frame(data: dict[str, Any]) -> dict[str, Any]:
    """*data*, a turn frame from a client, without the keys only the server
    may set: ``resume_paused`` would otherwise end or
    fail a paused turn the client merely knows the claim token of."""
    return {k: v for k, v in data.items() if k not in SERVER_ONLY_FRAME_KEYS}


def question_frame(request_id: UUID, pause: PauseInfo) -> dict[str, Any]:
    """The stored soft-limit question as the ``tool_limit_prompt`` frame
    (``ToolLimitPromptFrame``). ``request_id`` is the paused attempt's claim
    token: the reply names it, whichever device sends it, on any process."""
    return {
        "type": "tool_limit_prompt",
        "request_id": request_id.hex,
        "turn_id": pause.turn_id,
        "calls_made": pause.calls_made,
        "soft_limit": pause.soft_limit,
        "hard_limit": pause.hard_limit,
    }


def choice_frame(request_id: UUID, pause: PauseInfo) -> dict[str, Any] | None:
    """The stored ``ask_user`` question as the ``user_choice_prompt`` frame
    (``UserChoicePromptFrame``); None when the checkpoint holds no question.
    ``request_id`` is the paused attempt's claim token, as for the soft limit's
    question. The text is plain text, written by the model."""
    choice = pause.choice
    if choice is None:
        return None
    return {
        "type": "user_choice_prompt",
        "request_id": request_id.hex,
        "turn_id": pause.turn_id,
        "question": choice.question,
        "options": [dict(o) for o in choice.options],
        "multiple": choice.multiple,
        "allow_other": choice.allow_other,
        **({"secret": choice_secret_out(choice)} if choice.secret is not None else {}),
    }


def confirm_frame(request_id: UUID, pause: PauseInfo) -> dict[str, Any] | None:
    """The stored tool card as the ``tool_confirm_prompt`` frame
    (``ToolConfirmPromptFrame``); None when the checkpoint holds no pending call.
    ``request_id`` is the paused attempt's claim token. The arguments are the
    call's recorded form, each value shortened; the tool, server and every value
    are plain text."""
    confirm = pause.confirm
    if confirm is None:
        return None
    rows, more = confirm.card_arguments()
    return {
        "type": "tool_confirm_prompt",
        "request_id": request_id.hex,
        "turn_id": pause.turn_id,
        "tool": confirm.tool_label,
        "server": confirm.mcp_server_name,
        "arguments": rows,
        "more_arguments": more,
        "dont_ask_again_offered": confirm.dont_ask_again_offered,
        "destructive": confirm.destructive,
    }


def paused_state_frame(paused: PausedTurn) -> dict[str, Any]:
    """The ``turn_state`` frame of a paused turn."""
    return {
        "type": "turn_state",
        "conversation_id": str(paused.conversation_id),
        "status": "paused",
        "wait_reason": paused.reason.value,
        "turn_id": paused.pause.turn_id if paused.pause is not None else None,
        "user_message_id": str(paused.message_id),
        "text": "",
    }


def paused_frames(paused: PausedTurn) -> list[dict[str, Any]]:
    """What a client that attaches to a paused conversation is sent."""
    frames = [paused_state_frame(paused)]
    if paused.reason == TurnWaitReason.TOOL_LIMIT and paused.pause is not None:
        frames.append(question_frame(paused.claim, paused.pause))
    if paused.reason == TurnWaitReason.USER_CHOICE and paused.pause is not None:
        prompt = choice_frame(paused.claim, paused.pause)
        if prompt is not None:
            frames.append(prompt)
    if paused.reason == TurnWaitReason.TOOL_CONFIRM and paused.pause is not None:
        card = confirm_frame(paused.claim, paused.pause)
        if card is not None:
            frames.append(card)
    return frames


def live_turn_snapshot(
    live: LiveTurn,
    wait_reason: WaitReason | None = None,
    text: str = "",
    progress: dict[str, Any] | None = None,
) -> TurnSnapshot:
    """The snapshot of a turn another process runs (or that waits in the queue),
    from the database. The database knows no text: *text* is what the process
    that runs the turn answered when asked over the bus (see
    ``TurnRunner.ask_state``); empty when it did not answer, and a late joiner then
    sees "writing…" and then the answer; *progress* is the
    same process's latest progress line. *wait_reason*: why a queued turn waits
    (``turn_queue.queued_wait_reason``)."""
    queued = live.status == "queued"
    return TurnSnapshot(
        conversation_id=live.conversation_id,
        status="queued" if queued else "running",
        wait_reason=wait_reason if queued else None,
        turn_id=live.turn_id,
        user_message_id=live.message_id,
        text="" if queued else text,
        progress=None if queued else progress,
    )


async def answer_paused_question(
    frame: dict[str, Any],
    *,
    runner: TurnRunner,
    user_id: UUID,
    origin: FrameSubscriber,
) -> bool:
    """A ``tool_limit_reply``: Continue or Stop here for the paused turn whose
    claim token is the frame's ``request_id``. Scoped to *user_id*: another
    user's request id answers nothing. The first answer wins - it atomically
    takes the turn - and a late one is dropped (False); the caller then tells
    the sender the conversation's current state. True when this answer took
    the turn."""
    request_id = frame.get("request_id")
    answer = frame.get("continue")
    if not isinstance(request_id, str) or not isinstance(answer, bool):
        return False
    claimed = await answer_paused_turn(user_id, request_id, TurnWaitReason.TOOL_LIMIT)
    if claimed is None:
        return False
    await queue_resumed_turn(runner, user_id, claimed, "continue" if answer else "stop", origin)
    return True


async def answer_user_choice_question(
    frame: dict[str, Any],
    *,
    runner: TurnRunner,
    user_id: UUID,
    origin: FrameSubscriber,
) -> bool:
    """A ``user_choice_reply``: the employee's answer to, or Skip of,
    an ``ask_user`` question, for the paused turn whose claim token is the
    frame's ``request_id``. Validated against the stored question and scoped to
    *user_id* (``backend.services.paused_turns.answer_user_choice``): the first
    answer atomically takes the turn, which is then queued as a new attempt that
    completes the pending call with the answer; a late, invalid or foreign
    answer is dropped (False) and the caller tells the sender where the
    conversation is. An answer to a question past 24 hours resumes the turn as
    expired and counts as taken (True)."""
    request_id = frame.get("request_id")
    declined = frame.get("declined")
    if not isinstance(request_id, str) or not isinstance(declined, (bool, type(None))):
        return False
    outcome = await answer_user_choice(
        user_id,
        request_id,
        answer=frame.get("answer") if frame.get("answer") is not None else [],
        other_text=frame.get("other_text"),
        declined=declined is True,
        secret_value=frame.get("secret_value"),
    )
    if outcome.claimed is None:
        return False
    await queue_resumed_turn(runner, user_id, outcome.claimed, outcome.outcome, origin)
    return True


async def answer_tool_confirm_question(
    frame: dict[str, Any],
    *,
    runner: TurnRunner,
    user_id: UUID,
    origin: FrameSubscriber,
) -> bool:
    """A ``tool_confirm_reply``: the employee's Approve (``approved``
    true) or Decline of a tool card, for the paused turn whose claim token is the
    frame's ``request_id``. Scoped to *user_id* and claim-guarded
    (``backend.services.paused_turns.answer_tool_confirm``): the first answer
    atomically takes the turn, which is queued as a new attempt that runs the
    approved call (or tells the model it was declined); a late, foreign or
    unknown answer is dropped (False) and the caller tells the sender where the
    conversation is. An answer to a card past 24 hours resumes the turn as
    expired and counts as taken (True)."""
    request_id = frame.get("request_id")
    approved = frame.get("approved")
    # "Approve and don't ask again" - absent or null reads as false, and it
    # counts only together with `approved: true`; anything but a bool is invalid.
    dont_ask_again = frame.get("dont_ask_again", False)
    if dont_ask_again is None:
        dont_ask_again = False
    if (
        not isinstance(request_id, str)
        or not isinstance(approved, bool)
        or not isinstance(dont_ask_again, bool)
    ):
        return False
    outcome = await answer_tool_confirm(
        user_id, request_id, approved=approved, dont_ask_again=dont_ask_again and approved
    )
    if outcome.claimed is None:
        return False
    await queue_resumed_turn(runner, user_id, outcome.claimed, outcome.outcome, origin)
    return True


async def resume_desktop_paused_turns(*, runner: TurnRunner, user_id: UUID) -> int:
    """The user's desktop connected: resume every turn of theirs that waits
    for it. Returns how many were started."""
    started = 0
    for claimed in await claim_desktop_paused_turns(user_id):
        if await queue_resumed_turn(runner, user_id, claimed, None, None):
            started += 1
    return started


# Publishes in flight (kept referenced until done).
_publishing: set[asyncio.Task[None]] = set()


def _publish_in_background(
    runner: TurnRunner,
    user_id: UUID,
    conversation_id: UUID,
    frames: list[dict[str, Any]],
    exclude: FrameSubscriber | None,
) -> None:
    """Fan *frames* out to the watchers without making the caller wait for a
    slow one (the runner drops a subscriber that takes over 10 s; the caller is
    a socket's frame loop)."""

    async def _run() -> None:
        for frame in frames:
            await runner.publish(user_id, conversation_id, frame, exclude=exclude)

    task = asyncio.create_task(_run())
    _publishing.add(task)
    task.add_done_callback(_publishing.discard)


async def resume_if_desktop_arrived(*, runner: TurnRunner, user_id: UUID) -> int:
    """A turn just paused for the desktop: if the user's desktop connected in
    the moment between the turn finding none and the pause being stored (its
    ``relay_announce`` then found nothing paused to resume), resume it now.
    Otherwise nothing: the next announce does."""
    if relay_registry.get_active(str(user_id)) is None and not await relay_bus.probe(
        runner, user_id
    ):
        # No desktop on this process; ask the others (it may have
        # connected to another process in the moment between).
        return 0
    return await resume_desktop_paused_turns(runner=runner, user_id=user_id)


async def stop_paused_turn(
    runner: TurnRunner,
    actor: Actor,
    conversation_id: UUID,
    *,
    exclude: FrameSubscriber | None = None,
    publish: bool = True,
) -> list[dict[str, Any]] | None:
    """Stop for a paused turn - also what a new prompt in its conversation
    does: the turn ends as a Stop between calls (error ``stopped``, with
    Continue when it gathered tool calls, and Retry). None when the
    conversation has no paused turn (it was answered first, or never paused);
    otherwise the frames that describe the end, also published to every
    watcher but *exclude* (the caller sends them to the asker itself)."""
    ended = await end_paused_turn(actor.id, conversation_id)
    if ended is None:
        return None
    runner.supersede_paused(actor.id, conversation_id)
    return await _store_stopped_turn(
        runner, actor, conversation_id, ended, phase="paused", exclude=exclude, publish=publish
    )


async def stop_queued_turn(
    runner: TurnRunner,
    actor: Actor,
    conversation_id: UUID,
    *,
    exclude: FrameSubscriber | None = None,
) -> list[dict[str, Any]] | None:
    """Stop for a turn still WAITING in the runner queue:
    it leaves the queue (``queued`` -> ``ended`` in one guarded UPDATE) and ends
    like a Stop before any work - the prompt shows unanswered with Retry (and
    Continue, for a resumed attempt that kept tool calls). None when none waits:
    a runner took it first, and the Stop goes to that runner."""
    ended = await end_queued_turn(actor.id, conversation_id)
    if ended is None:
        return None
    return await _store_stopped_turn(
        runner, actor, conversation_id, ended, phase="queued", exclude=exclude, publish=True
    )


async def stop_dead_turn(
    runner: TurnRunner,
    actor: Actor,
    conversation_id: UUID,
    *,
    exclude: FrameSubscriber | None = None,
) -> list[dict[str, Any]] | None:
    """Stop for a turn whose PROCESS DIED: nobody
    answers a Stop for it, so once its heartbeat is older than
    ``CHAT_TURN_DEAD_AFTER_SECONDS`` the attempt is ended under its claim and
    recorded as stopped, exactly like a paused turn's Stop (the checkpoint goes
    onto the stopped reply: Continue and Retry). None when no dead turn exists
    (it is alive, or already over)."""
    ended = await end_dead_turn(actor.id, conversation_id, clear_checkpoint=True)
    if ended is None:
        return None
    return await _store_stopped_turn(
        runner, actor, conversation_id, ended, phase="dead", exclude=exclude, publish=True
    )


def _record_stopped_card(audit_event_id: UUID, ended: EndedPause, state) -> None:
    """A tool card ended by Stop: one `tool_confirm` trace row (outcome
    `stopped`, the arguments recorded as on the call itself) and an audit step saying the
    call did not run - the records a declined card leaves."""
    confirm = ended.confirm
    assert confirm is not None
    write_trace_event(
        audit_event_id,
        TOOL_CONFIRM_STOPPED_TRACE_SEQUENCE,
        TraceEventType.TOOL_CONFIRM,
        "chat",
        confirm_trace_payload(tool_confirm_record(confirm, TOOL_CONFIRM_STOPPED), ended.message_id),
    )
    write_audit_tool_call_step(
        audit_event_id,
        confirm.position,
        confirm.skill_name,
        "",
        confirm.mcp_server_name,
        confirm.mcp_tool,
        AuditStepStatus.ERROR,
        "Not run: the request to run this tool was stopped before the user answered",
        0,
        arguments=confirm.arguments,
        mcp_server_id=confirm.mcp_server_id,
    )


async def _store_stopped_turn(
    runner: TurnRunner,
    actor: Actor,
    conversation_id: UUID,
    ended: EndedPause,
    *,
    phase: str,
    exclude: FrameSubscriber | None,
    publish: bool,
) -> list[dict[str, Any]]:
    audit_event_id = uuid4()
    state = ended.state
    # The files the turn delivered before it paused go onto the
    # stopped reply (as a live Stop keeps them) and are not carried by its
    # checkpoint: a Continue must not adopt them a second time.
    delivered_files = list(state.delivered_files) if state is not None else []
    if state is not None and delivered_files:
        state = replace(state, delivered_files=())
    resume_json = resume_storable(state) if state is not None and state.calls else None
    calls = len(state.calls) if state is not None else 0
    skill_id = state.skill_id if state is not None else None
    stopped_secrets: list[SecretItemOut] = []
    try:
        async with session() as db:
            conv = await load_conversation_owned_by(db, conversation_id, actor.id)
            if conv is None:
                raise RuntimeError("conversation vanished")
            stopped_reply = await persist_assistant_message(
                db,
                conv,
                TURN_STOPPED_DETAIL,
                audit_event_id=audit_event_id,
                resume_state=resume_json,
                prompt_id=ended.message_id,
                # The step's persona (the checkpoint knows it); the step number is read off
                # the prompt, which names the step the turn was running.
                chain_persona_id=state.persona_id if state is not None else None,
            )
            stopped_reply_id = stopped_reply.id
            stopped_secrets = (await message_secrets.read_public(db, stopped_reply, actor.id))[0]
        if delivered_files:
            await adopt_pending_delivered_files(
                message_id=stopped_reply_id,
                user_id=actor.id,
                conversation_id=conversation_id,
                attachment_ids=delivered_files,
            )
    except Exception:
        logger.exception("Failed to store the stopped reply of paused turn in %s", conversation_id)
    if ended.confirm is not None:
        _record_stopped_card(audit_event_id, ended, state)
    write_trace_event(
        audit_event_id,
        _STOPPED_SEQ,
        TraceEventType.TURN_STOPPED,
        "chat",
        {"phase": phase, "calls": calls},
    )
    write_trace_event(
        audit_event_id,
        TURN_ERROR_TRACE_SEQUENCE,
        TraceEventType.TURN_ERROR,
        "chat",
        {"code": "stopped", **({"skill_id": str(skill_id)} if skill_id else {})},
    )
    # The stored checkpoint knows the persona, skill and last tool.
    stored_calls = tuple(state.calls) if state is not None else ()
    described = await describe_failed_turn(
        persona_id=state.persona_id if state is not None else None,
        skill_id=state.skill_id if state is not None else None,
        call=last_substantive_call(list(stored_calls)) if stored_calls else None,
        usage_calls=None,
        code="stopped",
        error_type=None,
    )
    write_audit_event(
        event_id=audit_event_id,
        user_id=actor.id,
        user_role=actor.role,
        status=AuditStatus.ERROR,
        conversation_id=conversation_id,
        skill_group=described.skill_group,
        skill_name=described.skill_name,
        mcp_server=described.mcp_server,
        mcp_server_id=described.mcp_server_id,
        mcp_tool=described.mcp_tool,
        arguments=described.arguments,
        dispatch_via=described.dispatch_via,
        error_code=described.error_code,
        error_phase=described.error_phase,
        error_type=described.error_type,
        response_summary=TURN_STOPPED_DETAIL,
        latency_ms=0,
    )
    error: dict[str, Any] = {
        "type": "error",
        # Names the conversation: a Stop sent for one that is not open must not
        # end the turn a client is showing.
        "conversation_id": str(conversation_id),
        "code": "stopped",
        "detail": TURN_STOPPED_DETAIL,
        "retryable": error_retryable("stopped"),
        "wrote_tools": list(state_writes(state)),
        "skills_changed": False,
        "user_message_id": str(ended.message_id),
    }
    if stopped_secrets:
        # The secrets minted before the pause are in the box under this reply.
        error["secrets"] = [s.model_dump(mode="json") for s in stopped_secrets]
        error["message_id"] = str(stopped_reply_id)
    if resume_json is not None:
        error["can_continue"] = True
    idle = {
        "type": "turn_state",
        "conversation_id": str(conversation_id),
        "status": "idle",
        "wait_reason": None,
        "turn_id": None,
        "user_message_id": str(ended.message_id),
        "text": "",
    }
    frames = [error, idle]
    # The sidebar dot of every device of the owner: the
    # stopped turn is over. Always, also when the frames above are not published
    # (the pausing turn's own task may still be winding down: `supersede_paused`
    # makes it announce nothing more, and its pause was announced when it
    # happened, so nothing of it can land after this).
    runner.publish_user(actor.id, activity_frame(conversation_id, ConversationActivity.STOPPED))
    if publish:
        _publish_in_background(runner, actor.id, conversation_id, frames, exclude)
    return frames


async def stop_paused_turn_for_new_prompt(
    runner: TurnRunner,
    actor: Actor,
    data: dict[str, Any],
    exclude: FrameSubscriber | None = None,
) -> list[dict[str, Any]]:
    """A new prompt in a conversation whose turn is PAUSED counts as Stop
    (the paused turn ends first, error
    ``stopped``, Continue and Retry stay offered on it), then the prompt runs.
    Only a plain new prompt of an existing conversation does this - a Retry,
    Continue or resume frame names a prompt of its own, and a conversation whose
    turn is queued or running is refused by the runner instead
    (``turn_in_progress``). Returns the frames that describe the stop, for the
    sender (empty when nothing was paused)."""
    if (
        not data.get("conversation_id")
        or data.get("retry_of")
        or data.get("resume_of")
        or data.get("continue_of")
    ):
        return []
    try:
        conversation_id = UUID(str(data["conversation_id"]))
    except (ValueError, TypeError):
        return []
    if runner.snapshot(actor.id, conversation_id).status != "idle":
        return []
    try:
        return await stop_paused_turn(runner, actor, conversation_id, exclude=exclude) or []
    except Exception:
        logger.exception("Stopping the paused turn of %s failed", conversation_id)
        return []


def state_writes(state) -> list[str]:
    """The ``"<tool> (<server>)"`` labels of the writes a stored state records."""
    return [w.label for w in state.writes] if state is not None else []


async def paused_turn_of(user_id: UUID, conversation_id: UUID) -> PausedTurn | None:
    """The conversation's paused turn, from the row (the read API and ``watch``)."""
    return await read_paused_turn(user_id, conversation_id)
