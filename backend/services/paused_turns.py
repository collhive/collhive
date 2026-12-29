"""Paused chat turns: the pauses that hold no task.

A chat turn that must wait for the employee (the soft tool-call limit's
question) or for their desktop app does not wait inside its task: it stores its
checkpoint, sets ``messages.turn_status`` to ``paused`` with a clear
``turn_wait_reason`` (``tool_limit | desktop``), and its task ends
(``backend.services.turn_heartbeat.pause_turn_attempt``). Nothing in the
process represents it any more, so it costs no slot, no per-user count and no
connection, and it survives a restart. This module is everything the DATABASE
side of waking one up needs:

- ``read_paused_turn`` - the conversation's paused turn and, for the soft limit,
  its question, read from the row (a reloaded tab, another device, a restart);
- ``answer_paused_turn`` - the employee's answer: an atomic ``paused`` ->
  ``queued`` transition under a fresh claim, so the FIRST answer wins and a
  second one finds nothing to answer;
- ``claim_desktop_paused_turns`` - the same transition for every desktop-paused
  turn of a user, when their desktop connects;
- ``end_paused_turn`` - Stop (and a new prompt): the paused -> ended transition
  that hands the checkpoint to the caller, who stores the stopped reply.

Every function is scoped to the caller's own user: a conversation is looked up
through its owner, so another user's request id or conversation id matches
nothing. The claimed turn is then started as a NEW ATTEMPT of the same prompt
(``backend/api/chat_pauses.py``), going through the runner's queue like any
start.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import select, update

from backend.agents.resume import (
    PAUSE_EXPIRED,
    TOOL_CONFIRM_APPROVED,
    TOOL_CONFIRM_APPROVED_DONT_ASK_AGAIN,
    TOOL_CONFIRM_DECLINED,
    TOOL_CONFIRM_EXPIRED,
    USER_CHOICE_ANSWERED,
    USER_CHOICE_EXPIRED,
    USER_CHOICE_SKIPPED,
    ChoiceReply,
    PauseInfo,
    PendingConfirm,
    ResumeState,
    validate_choice_reply,
    validate_secret_value,
)
from backend.constants import (
    ASK_USER_OTHER_TEXT_MAX_CHARS,
    TOOL_CONFIRM_EXPIRY_SECONDS,
    USER_CHOICE_EXPIRY_SECONDS,
)
from backend.db.constants import TurnStatus, TurnWaitReason
from backend.db.models.conversations import Conversation, Message
from backend.schemas.conversations import ActiveTurnConfirmArgumentOut, ActiveTurnConfirmOut
from backend.services import turn_secrets
from backend.services._conversations_crypto import (
    encrypt_message_content,
    try_decrypt_message_content,
)
from backend.services._session import session
from backend.services.tool_ask_grants import dont_ask_again_offered

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PausedTurn:
    """A conversation's paused turn, as the row holds it."""

    message_id: UUID
    conversation_id: UUID
    # The pausing attempt's claim token: the id the soft-limit question is
    # answered by (the frame's ``request_id`` is its hex).
    claim: UUID
    reason: TurnWaitReason
    # From the encrypted checkpoint; None when it cannot be read.
    pause: PauseInfo | None = None
    # The persona step of a chained turn it paused on (``messages.chain_step`` of the
    # prompt; 0 for the first persona or a turn that is not chained).
    chain_step: int = 0


@dataclass(frozen=True)
class ClaimedPause:
    """A paused turn claimed for a new attempt (now ``queued`` under *claim*)."""

    message_id: UUID
    conversation_id: UUID
    claim: UUID
    reason: TurnWaitReason
    pause: PauseInfo | None = None


async def _read_state(db, user_id: UUID, checkpoint: bytes | None) -> ResumeState | None:
    if checkpoint is None:
        return None
    try:
        # A savepoint: a failed decrypt must not abort the caller's transaction.
        text = await try_decrypt_message_content(db, checkpoint, user_id)
        if text is None:
            raise ValueError("undecryptable")
        return ResumeState.loads(text)
    except Exception:  # an unreadable checkpoint is a state, not a crash
        logger.warning("A paused turn's checkpoint cannot be read", exc_info=True)
        return None


async def read_paused_turn(user_id: UUID, conversation_id: UUID) -> PausedTurn | None:
    """The paused turn of *user_id*'s conversation *conversation_id*, or None
    (not paused, or not the user's conversation)."""
    async with session() as db:
        row = (
            await db.execute(
                select(
                    Message.id,
                    Message.heartbeat_claim,
                    Message.turn_wait_reason,
                    Message.turn_checkpoint,
                    Message.chain_step,
                )
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Message.conversation_id == conversation_id,
                    Conversation.user_id == user_id,
                    Message.role == "user",
                    Message.turn_status == TurnStatus.PAUSED.value,
                )
                .order_by(Message.sequence.desc())
                .limit(1)
            )
        ).first()
        if row is None or row.heartbeat_claim is None or row.turn_wait_reason is None:
            return None
        state = await _read_state(db, user_id, row.turn_checkpoint)
        return PausedTurn(
            message_id=row.id,
            conversation_id=conversation_id,
            claim=row.heartbeat_claim,
            reason=TurnWaitReason(row.turn_wait_reason),
            pause=state.pause if state is not None else None,
            chain_step=row.chain_step or 0,
        )


async def read_paused_turns(user_id: UUID, conversation_ids: list[UUID]) -> dict[UUID, PausedTurn]:
    """The paused turn of each of *user_id*'s conversations in *conversation_ids*
    that has one, in ONE session and one statement. The encrypted checkpoint is
    read only for a turn paused for ``tool_confirm`` (the one whose stored card a
    caller shows); every other pause comes back with ``pause=None`` and just its
    reason. Another user's conversation is absent."""
    if not conversation_ids:
        return {}
    async with session() as db:
        rows = (
            await db.execute(
                select(
                    Message.conversation_id,
                    Message.id,
                    Message.heartbeat_claim,
                    Message.turn_wait_reason,
                    Message.turn_checkpoint,
                )
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Message.conversation_id.in_(conversation_ids),
                    Conversation.user_id == user_id,
                    Message.role == "user",
                    Message.turn_status == TurnStatus.PAUSED.value,
                )
                .distinct(Message.conversation_id)
                .order_by(Message.conversation_id, Message.sequence.desc())
            )
        ).all()
        out: dict[UUID, PausedTurn] = {}
        for row in rows:
            if row.heartbeat_claim is None or row.turn_wait_reason is None:
                continue
            reason = TurnWaitReason(row.turn_wait_reason)
            state = (
                await _read_state(db, user_id, row.turn_checkpoint)
                if reason == TurnWaitReason.TOOL_CONFIRM
                else None
            )
            out[row.conversation_id] = PausedTurn(
                message_id=row.id,
                conversation_id=row.conversation_id,
                claim=row.heartbeat_claim,
                reason=reason,
                pause=state.pause if state is not None else None,
            )
        return out


def active_confirm(paused: PausedTurn) -> ActiveTurnConfirmOut | None:
    """The stored tool card of a turn paused for `tool_confirm` (None for any other
    pause, or when its checkpoint cannot be read) - as `GET /api/conversations/{id}`
    shows it in `active_turn.confirm`."""
    pause = paused.pause
    if pause is None or pause.confirm is None or paused.reason != TurnWaitReason.TOOL_CONFIRM:
        return None
    rows, more = pause.confirm.card_arguments()
    return ActiveTurnConfirmOut(
        request_id=paused.claim.hex,
        tool=pause.confirm.tool_label,
        server=pause.confirm.mcp_server_name,
        arguments=[ActiveTurnConfirmArgumentOut(**r) for r in rows],
        more_arguments=more,
        dont_ask_again_offered=pause.confirm.dont_ask_again_offered,
        destructive=pause.confirm.destructive,
    )


def _claim_statement(user_id: UUID | None):
    """The atomic paused -> queued update of a user's paused turns (every user's
    when *user_id* is None - the expiry sweep)."""
    stmt = update(Message).where(Message.turn_status == TurnStatus.PAUSED.value)
    if user_id is not None:
        stmt = stmt.where(
            Message.conversation_id.in_(
                select(Conversation.id).where(Conversation.user_id == user_id)
            )
        )
    return (
        stmt.values(
            turn_status=TurnStatus.QUEUED.value,
            turn_wait_reason=None,
            heartbeat_at=sa.func.clock_timestamp(),
            heartbeat_ended=False,
            heartbeat_claim=sa.func.gen_random_uuid(),
            turn_paused_at=None,
            # The new attempt is queued by `turn_queue.enqueue_attempt` once its
            # request is stored (until then no runner takes it).
            turn_request=None,
            turn_queued_at=None,
            turn_runner_id=None,
        )
        .returning(
            Message.id,
            Message.conversation_id,
            Message.heartbeat_claim,
        )
        .execution_options(synchronize_session=False)
    )


async def answer_paused_turn(
    user_id: UUID, request_id: str, reason: TurnWaitReason = TurnWaitReason.TOOL_LIMIT
) -> ClaimedPause | None:
    """Take the employee's answer to the question of the paused turn whose
    claim token is *request_id*: atomically ``paused`` -> ``queued`` under a
    fresh claim. None when *request_id* is not a claim token, names nothing
    paused for *reason*, belongs to another user, or was already answered -
    the first answer wins, committed before anything else happens."""
    try:
        claim = UUID(request_id)
    except (ValueError, AttributeError, TypeError):
        return None
    async with session() as db:
        # The reason is read first only to keep the state a late answer sees
        # exact; the UPDATE below is what decides.
        checkpoint = (
            await db.execute(
                select(Message.turn_checkpoint)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Message.heartbeat_claim == claim,
                    Message.turn_status == TurnStatus.PAUSED.value,
                    Conversation.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        stmt = _claim_statement(user_id).where(
            Message.heartbeat_claim == claim,
            Message.turn_wait_reason == reason.value,
        )
        row = (await db.execute(stmt)).first()
        await db.commit()
        if row is None:
            return None
        state = await _read_state(db, user_id, checkpoint)
        return ClaimedPause(
            message_id=row.id,
            conversation_id=row.conversation_id,
            claim=row.heartbeat_claim,
            reason=reason,
            pause=state.pause if state is not None else None,
        )


UserChoiceAnswerOutcome = Literal["answered", "skipped", "expired", "refused"]


@dataclass(frozen=True)
class UserChoiceAnswer:
    """What came of an answer to an ``ask_user`` question: ``answered`` (the
    reply was valid and the turn is claimed with it), ``skipped`` (Skip),
    ``expired`` (the question was already past its 24 hours: the answer is not
    used and the turn resumes as if skipped), or ``refused`` (nothing to answer:
    not this user's, already answered or stopped, an invalid reply). *claimed* is
    set unless refused."""

    outcome: UserChoiceAnswerOutcome
    claimed: ClaimedPause | None = None


def user_choice_expiry_cutoff(now: datetime | None = None) -> datetime:
    """The instant before which a ``user_choice`` pause has expired."""
    return (now or datetime.now(UTC)) - timedelta(seconds=USER_CHOICE_EXPIRY_SECONDS)


async def answer_user_choice(
    user_id: UUID,
    request_id: str,
    *,
    answer: object = None,
    other_text: object = None,
    declined: bool = False,
    secret_value: object = None,
    now: datetime | None = None,
) -> UserChoiceAnswer:
    """Take the employee's answer to the ``ask_user`` question of the paused turn
    whose claim token is *request_id*: validated server-side
    against the stored question - every label must be one of the offered
    options, ``other_text`` only when the question allows it and at most
    ``ASK_USER_OTHER_TEXT_MAX_CHARS`` - then atomically ``paused`` -> ``queued``
    under a fresh claim, the answer stored in the (encrypted) checkpoint. The
    first answer wins; a second finds nothing paused. Only the conversation's
    owner can answer (the lookup goes through it). A question past
    ``USER_CHOICE_EXPIRY_SECONDS`` is claimed as expired whatever the reply says.
    Nothing is claimed for an invalid reply.

    A SECRET question's answer is *secret_value* (one non-empty string, at most
    ``ASK_USER_SECRET_MAX_CHARS``): it is sealed on the turn's prompt row in the same transaction as
    the claim (``backend.services.turn_secrets``) and the checkpoint keeps only its number."""
    refused = UserChoiceAnswer("refused")
    try:
        claim = UUID(request_id)
    except (ValueError, AttributeError, TypeError):
        return refused
    async with session() as db:
        row = (
            await db.execute(
                select(
                    Message.id,
                    Message.conversation_id,
                    Message.turn_checkpoint,
                    Message.turn_paused_at,
                )
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Message.heartbeat_claim == claim,
                    Message.turn_status == TurnStatus.PAUSED.value,
                    Message.turn_wait_reason == TurnWaitReason.USER_CHOICE.value,
                    Conversation.user_id == user_id,
                )
            )
        ).first()
        if row is None:
            return refused
        state = await _read_state(db, user_id, row.turn_checkpoint)
        pause = state.pause if state is not None else None
        if state is None or pause is None or pause.choice is None:
            return refused
        paused_at = row.turn_paused_at
        expired = paused_at is not None and paused_at <= user_choice_expiry_cutoff(now)
        reply = None
        if expired:
            outcome: UserChoiceAnswerOutcome = USER_CHOICE_EXPIRED  # type: ignore[assignment]
        elif declined:
            outcome = USER_CHOICE_SKIPPED  # type: ignore[assignment]
        elif pause.choice.secret is not None:
            value = validate_secret_value(secret_value)
            if value is None:
                return refused
            secret_id = await turn_secrets.seal_in(
                db,
                row.conversation_id,
                row.id,
                user_id,
                value=value,
                tool=pause.choice.secret.tool,
                server_id=str(pause.choice.secret.server_id),
                origin=pause.choice.secret.origin,
                call_id=pause.choice.tool_call_id,
            )
            if secret_id is None:
                return refused
            reply = ChoiceReply(secret_id=secret_id)
            outcome = USER_CHOICE_ANSWERED  # type: ignore[assignment]
        else:
            reply = validate_choice_reply(
                pause.choice, answer, other_text, ASK_USER_OTHER_TEXT_MAX_CHARS
            )
            if reply is None:
                return refused
            outcome = USER_CHOICE_ANSWERED  # type: ignore[assignment]
        # The outcome (and the reply) go into the encrypted checkpoint at claim
        # time: a requeued attempt keeps `expired`, whatever the request says.
        pause = replace(pause, reply=reply, outcome=outcome)
        state = replace(state, pause=pause)
        extra: dict = {"turn_checkpoint": await encrypt_message_content(db, state.dumps(), user_id)}
        claim_stmt = _claim_statement(user_id).where(
            Message.heartbeat_claim == claim,
            Message.turn_wait_reason == TurnWaitReason.USER_CHOICE.value,
        )
        if extra:
            claim_stmt = claim_stmt.values(**extra)
        updated = (await db.execute(claim_stmt)).first()
        if updated is None:
            await db.rollback()  # a value sealed for an answer that lost the claim goes with it
            return refused
        await db.commit()
        return UserChoiceAnswer(
            outcome,
            ClaimedPause(
                message_id=updated.id,
                conversation_id=updated.conversation_id,
                claim=updated.heartbeat_claim,
                reason=TurnWaitReason.USER_CHOICE,
                pause=pause,
            ),
        )


async def claim_expired_pauses(
    reason: TurnWaitReason, now: datetime | None = None, limit: int = 100
) -> list[tuple[UUID, ClaimedPause]]:
    """Every ``ask_user`` question left unanswered for ``USER_CHOICE_EXPIRY_SECONDS``
    (decision 2026-10-29), claimed for a new attempt that resumes as
    if Skip was pressed: ``(user_id, claimed)`` pairs, at most *limit*. Each is
    moved atomically, so two runners sweeping together never resume one turn
    twice. A paused turn holds no slot and counts against nobody's running-turns
    limit, however long it waits."""
    seconds = (
        TOOL_CONFIRM_EXPIRY_SECONDS
        if reason == TurnWaitReason.TOOL_CONFIRM
        else USER_CHOICE_EXPIRY_SECONDS
    )
    cutoff = (now or datetime.now(UTC)) - timedelta(seconds=seconds)
    async with session() as db:
        expired_ids = (
            select(Message.id)
            .where(
                Message.turn_status == TurnStatus.PAUSED.value,
                Message.turn_wait_reason == reason.value,
                Message.turn_paused_at <= cutoff,
            )
            .order_by(Message.turn_paused_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        rows = (await db.execute(_claim_statement(None).where(Message.id.in_(expired_ids)))).all()
        claimed: list[tuple[UUID, ClaimedPause]] = []
        for row in rows:
            owner = (
                await db.execute(
                    select(Conversation.user_id, Message.turn_checkpoint)
                    .join(Message, Message.conversation_id == Conversation.id)
                    .where(Message.id == row.id)
                )
            ).first()
            if owner is None:
                continue
            state = await _read_state(db, owner.user_id, owner.turn_checkpoint)
            pause = state.pause if state is not None else None
            if state is not None and pause is not None:
                # Written before the commit: the claimed row is `queued` with no
                # request, so no runner can take it until this is stored.
                pause = replace(pause, outcome=PAUSE_EXPIRED)
                state = replace(state, pause=pause)
                await db.execute(
                    update(Message)
                    .where(Message.id == row.id)
                    .values(
                        turn_checkpoint=await encrypt_message_content(
                            db, state.dumps(), owner.user_id
                        )
                    )
                )
            claimed.append(
                (
                    owner.user_id,
                    ClaimedPause(
                        message_id=row.id,
                        conversation_id=row.conversation_id,
                        claim=row.heartbeat_claim,
                        reason=reason,
                        pause=pause,
                    ),
                )
            )
        await db.commit()
        return claimed


async def claim_expired_user_choices(
    now: datetime | None = None, limit: int = 100
) -> list[tuple[UUID, ClaimedPause]]:
    """Every ``ask_user`` question left unanswered for ``USER_CHOICE_EXPIRY_SECONDS``
    claimed for a new attempt that resumes as if Skip was pressed."""
    return await claim_expired_pauses(TurnWaitReason.USER_CHOICE, now, limit)


async def claim_expired_tool_confirms(
    now: datetime | None = None, limit: int = 100
) -> list[tuple[UUID, ClaimedPause]]:
    """Every tool card left unanswered for ``TOOL_CONFIRM_EXPIRY_SECONDS``, claimed for a new
    attempt that resumes as Decline (``expired``)."""
    return await claim_expired_pauses(TurnWaitReason.TOOL_CONFIRM, now, limit)


@dataclass(frozen=True)
class ToolConfirmAnswer:
    """What came of an answer to a tool card: ``claimed`` is set unless refused
    (not this user's, already answered or stopped, no such card); *outcome* is
    ``approved``, ``declined`` or ``expired`` (the card was already past 24 hours:
    the answer is not used and the turn resumes as declined)."""

    outcome: str
    claimed: ClaimedPause | None = None


async def answer_tool_confirm(
    user_id: UUID,
    request_id: str,
    *,
    approved: bool,
    dont_ask_again: bool = False,
    now: datetime | None = None,
) -> ToolConfirmAnswer:
    """Take the employee's Approve / Decline of the tool card of the paused turn
    whose claim token is *request_id*: atomically ``paused`` ->
    ``queued`` under a fresh claim, the outcome stored in the encrypted checkpoint
    so a requeued attempt keeps it. Only the conversation's owner can answer; the
    first answer wins; a card past ``TOOL_CONFIRM_EXPIRY_SECONDS`` is claimed as
    expired whatever the reply says.

    *dont_ask_again* counts only with *approved*: the outcome is then
    ``approved_dont_ask_again`` when the card could offer it (the effective profile
    allows it and the tool's admin mode is not ``ask``), else a plain ``approved`` -
    logged, never an error to the employee. The grant itself is recorded by the
    attempt that resumes the turn."""
    refused = ToolConfirmAnswer("refused")
    try:
        claim = UUID(request_id)
    except (ValueError, AttributeError, TypeError):
        return refused
    async with session() as db:
        row = (
            await db.execute(
                select(Message.turn_checkpoint, Message.turn_paused_at)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Message.heartbeat_claim == claim,
                    Message.turn_status == TurnStatus.PAUSED.value,
                    Message.turn_wait_reason == TurnWaitReason.TOOL_CONFIRM.value,
                    Conversation.user_id == user_id,
                )
            )
        ).first()
        if row is None:
            return refused
        state = await _read_state(db, user_id, row.turn_checkpoint)
        pause = state.pause if state is not None else None
        if state is None or pause is None or pause.confirm is None:
            return refused
        cutoff = (now or datetime.now(UTC)) - timedelta(seconds=TOOL_CONFIRM_EXPIRY_SECONDS)
        expired = row.turn_paused_at is not None and row.turn_paused_at <= cutoff
        outcome = (
            TOOL_CONFIRM_EXPIRED
            if expired
            else TOOL_CONFIRM_APPROVED
            if approved
            else TOOL_CONFIRM_DECLINED
        )
        if outcome == TOOL_CONFIRM_APPROVED and dont_ask_again:
            # Both the card's stored offer (the employee was shown the choice) and the
            # live rule (profile and admin Ask now) must allow it.
            if pause.confirm.dont_ask_again_offered and await dont_ask_again_offered(
                db, user_id, pause.confirm.mcp_server_id, pause.confirm.mcp_tool
            ):
                outcome = TOOL_CONFIRM_APPROVED_DONT_ASK_AGAIN
            else:
                logger.info(
                    "Don't-ask-again plain Approve (not offered, profile or admin Ask): "
                    "user=%s server=%s tool=%s",
                    user_id,
                    pause.confirm.mcp_server_id,
                    pause.confirm.mcp_tool,
                )
        pause = replace(pause, outcome=outcome)
        state = replace(state, pause=pause)
        updated = (
            await db.execute(
                _claim_statement(user_id)
                .where(
                    Message.heartbeat_claim == claim,
                    Message.turn_wait_reason == TurnWaitReason.TOOL_CONFIRM.value,
                )
                .values(turn_checkpoint=await encrypt_message_content(db, state.dumps(), user_id))
            )
        ).first()
        await db.commit()
        if updated is None:
            return refused
        return ToolConfirmAnswer(
            outcome,
            ClaimedPause(
                message_id=updated.id,
                conversation_id=updated.conversation_id,
                claim=updated.heartbeat_claim,
                reason=TurnWaitReason.TOOL_CONFIRM,
                pause=pause,
            ),
        )


async def claim_desktop_paused_turns(user_id: UUID) -> list[ClaimedPause]:
    """Every desktop-paused turn of *user_id*, claimed for a new attempt (the
    user's desktop just connected). Each is moved atomically, so two desktops
    announcing together never start one turn twice."""
    async with session() as db:
        rows = (
            await db.execute(
                _claim_statement(user_id).where(
                    Message.turn_wait_reason == TurnWaitReason.DESKTOP.value
                )
            )
        ).all()
        await db.commit()
        claimed: list[ClaimedPause] = []
        for row in rows:
            checkpoint = (
                await db.execute(select(Message.turn_checkpoint).where(Message.id == row.id))
            ).scalar_one_or_none()
            state = await _read_state(db, user_id, checkpoint)
            claimed.append(
                ClaimedPause(
                    message_id=row.id,
                    conversation_id=row.conversation_id,
                    claim=row.heartbeat_claim,
                    reason=TurnWaitReason.DESKTOP,
                    pause=state.pause if state is not None else None,
                )
            )
        return claimed


@dataclass(frozen=True)
class EndedPause:
    """A paused turn ended by Stop: what the stopped reply is built from."""

    message_id: UUID
    conversation_id: UUID
    sequence: int
    # The checkpoint's state (its pause removed), None when unreadable.
    state: ResumeState | None
    # The tool card the stopped pause was waiting on, if any.
    confirm: PendingConfirm | None = None


async def end_paused_turn(user_id: UUID, conversation_id: UUID) -> EndedPause | None:
    """Stop for a paused turn: atomically ``paused`` -> ``ended`` (committed
    at once; None when the conversation has no paused turn of this user - it
    was answered first). The checkpoint is returned so the caller can store it
    on the stopped reply, which is what Continue resumes from, and is cleared
    from the prompt."""
    async with session() as db:
        checkpoint = (
            await db.execute(
                select(Message.turn_checkpoint)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Message.conversation_id == conversation_id,
                    Conversation.user_id == user_id,
                    Message.role == "user",
                    Message.turn_status == TurnStatus.PAUSED.value,
                )
                .order_by(Message.sequence.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        row = (
            await db.execute(
                update(Message)
                .where(
                    Message.conversation_id == conversation_id,
                    Message.role == "user",
                    Message.turn_status == TurnStatus.PAUSED.value,
                    Message.conversation_id.in_(
                        select(Conversation.id).where(Conversation.user_id == user_id)
                    ),
                )
                .values(
                    turn_status=TurnStatus.ENDED.value,
                    turn_wait_reason=None,
                    turn_checkpoint=None,
                    turn_paused_at=None,
                    heartbeat_ended=True,
                    **turn_secrets.clear_statement(),
                )
                .returning(Message.id, Message.sequence)
                .execution_options(synchronize_session=False)
            )
        ).first()
        await db.commit()
        if row is None:
            return None
        state = await _read_state(db, user_id, checkpoint)
        confirm = None
        if state is not None and state.pause is not None:
            confirm = state.pause.confirm
            state = replace(state, pause=None)
        return EndedPause(
            message_id=row.id,
            conversation_id=conversation_id,
            sequence=row.sequence,
            state=state,
            confirm=confirm,
        )


async def end_dead_turn(
    user_id: UUID, conversation_id: UUID, *, clear_checkpoint: bool = False
) -> EndedPause | None:
    """End the conversation's turn whose runner died: the attempt is running (or still being
    stored), its heartbeat is
    older than ``CHAT_TURN_DEAD_AFTER_SECONDS`` (a live turn beats every
    ``CHAT_TURN_HEARTBEAT_INTERVAL_SECONDS``), and the attempt is ended under
    its own claim in one guarded UPDATE - so a turn that beats again in that
    instant is never ended, and two callers cannot both end it. The checkpoint
    is kept (Continue stays offered) unless *clear_checkpoint*, for a Stop that
    stores it on the stopped reply. None when no turn qualifies. A prompt stored
    before queued turns existed has no ``turn_status`` and keeps the earlier age rule.

    This is what a STOP on a dead turn does; the read, a runner's
    poll and a new prompt instead put a dead turn back on the queue
    (``backend.services.turn_queue.requeue_dead_turns``)."""
    from backend.services.turn_queue import dead_clause

    async with session() as db:
        checkpoint = (
            await db.execute(
                select(Message.turn_checkpoint)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(*_dead_predicate(user_id, conversation_id))
                .order_by(Message.sequence.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        values: dict = {
            "turn_status": TurnStatus.ENDED.value,
            "turn_wait_reason": None,
            "heartbeat_ended": True,
            **turn_secrets.clear_statement(),
        }
        if clear_checkpoint:
            values["turn_checkpoint"] = None
        row = (
            await db.execute(
                update(Message)
                .where(
                    Message.id.in_(
                        select(Message.id)
                        .join(Conversation, Conversation.id == Message.conversation_id)
                        .where(*_dead_predicate(user_id, conversation_id))
                    ),
                    # Still dead at the moment of the write (a late beat wins).
                    dead_clause(),
                )
                .values(**values)
                .returning(Message.id, Message.sequence)
                .execution_options(synchronize_session=False)
            )
        ).first()
        await db.commit()
        if row is None:
            return None
        state = await _read_state(db, user_id, checkpoint)
        if state is not None and state.pause is not None:
            state = replace(state, pause=None)
        return EndedPause(
            message_id=row.id, conversation_id=conversation_id, sequence=row.sequence, state=state
        )


def _dead_predicate(user_id: UUID, conversation_id: UUID) -> tuple:
    from backend.services.turn_queue import dead_clause

    return (
        Message.conversation_id == conversation_id,
        Conversation.user_id == user_id,
        Message.role == "user",
        Message.automation_run_id.is_(None),
        dead_clause(),
    )


async def is_still_paused(message_id: UUID, claim: UUID) -> bool:
    """True while *message_id* is still paused under *claim* - the pause just
    stored has not been stopped, answered or replaced since."""
    async with session() as db:
        status = (
            await db.execute(
                select(Message.turn_status).where(
                    Message.id == message_id, Message.heartbeat_claim == claim
                )
            )
        ).scalar_one_or_none()
        return status == TurnStatus.PAUSED.value
