"""The sidebar dot of a conversation.

``activity`` is DERIVED, never stored, so it is right after a reload, on any
device and on any process:

- the conversation's latest chat prompt (a user message that is not an
  automation run's) says whether a turn is ``queued``/``running`` (busy; a
  ``running`` one whose heartbeat went stale is a dead turn, shown as failed -
  Continue/Retry is offered), ``paused`` (needs input), or ``ended``;
- an ended turn's outcome is its latest reply: a stopped answer or a reply whose
  turn ended with the ``stopped`` error is ``stopped``; an error reply is
  ``failed``; anything else is ``ready``;
- it is shown only while that end message is NOT the conversation's seen marker
  (``conversations.last_seen_message_id``, set by ``mark_conversation_seen``).
  The end message is the latest reply; a turn that ended with NO reply (a
  graceful-shutdown cancel, an unhandled crash) or died (a stale heartbeat) is
  ``failed`` and its end message is the prompt itself, which ``mark_conversation_seen``
  records once the turn is settled.

``activities_for`` answers for a whole list in ONE statement (``DISTINCT ON``
subqueries, no per-conversation query). A Continue turn stores no prompt
status, so ``with_runner`` overlays what this process's runner is running.

Everything is scoped to the owner: a conversation of somebody else matches
nothing.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import CHAT_TURN_HEARTBEAT_STALE_SECONDS
from backend.db.constants import (
    AuditStatus,
    ConversationActivity,
    CutOffReason,
    TraceEventType,
    TurnStatus,
)
from backend.db.models.conversations import Conversation, Message
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.services._session import session
from backend.services.turn_queue import waiting_clause

_ERROR_STATUSES = (AuditStatus.ERROR.value, AuditStatus.RBAC_DENIED.value)


def _classify(row) -> ConversationActivity | None:
    status = row.turn_status
    if status is None:
        return None
    if status in (TurnStatus.QUEUED.value, TurnStatus.RUNNING.value):
        if not row.heartbeat_stale:
            return ConversationActivity.BUSY
        # A running turn beats; a stale beat is a process that died: failed
        # (Continue/Retry offered) until the owner has seen it.
        return None if row.prompt_id == row.last_seen_message_id else ConversationActivity.FAILED
    if status == TurnStatus.PAUSED.value:
        return ConversationActivity.NEEDS_INPUT
    if row.reply_id is None:
        # Ended with no reply (a shutdown cancel, a crash): failed until seen.
        return None if row.prompt_id == row.last_seen_message_id else ConversationActivity.FAILED
    if row.reply_id == row.last_seen_message_id:
        return None
    if row.cut_off_reason == CutOffReason.STOPPED.value:
        return ConversationActivity.STOPPED
    if row.audit_status in _ERROR_STATUSES:
        return ConversationActivity.STOPPED if row.turn_stopped else ConversationActivity.FAILED
    return ConversationActivity.READY


async def activities_for(
    db: AsyncSession, user_id: UUID, ids: list[UUID]
) -> dict[UUID, ConversationActivity | None]:
    """The DB-derived activity of each of the caller's own conversations in
    *ids* (one statement). Ids that are not the caller's are absent."""
    if not ids:
        return {}
    latest_prompt = (
        select(
            Message.conversation_id.label("conversation_id"),
            Message.id.label("prompt_id"),
            Message.sequence.label("sequence"),
            Message.turn_status.label("turn_status"),
            (
                sa.and_(
                    Message.heartbeat_ended.is_(False),
                    Message.heartbeat_at
                    < sa.func.clock_timestamp()
                    - timedelta(seconds=CHAT_TURN_HEARTBEAT_STALE_SECONDS),
                    # Nothing beats an attempt waiting in
                    # the runner queue - it is busy, however long it waits.
                    sa.not_(waiting_clause()),
                )
            ).label("heartbeat_stale"),
        )
        .where(
            Message.conversation_id.in_(ids),
            Message.role == "user",
            Message.automation_run_id.is_(None),
        )
        .distinct(Message.conversation_id)
        .order_by(Message.conversation_id, Message.sequence.desc())
        .subquery("lp")
    )
    reply = (
        select(
            Message.conversation_id.label("conversation_id"),
            Message.id.label("reply_id"),
            Message.cut_off_reason.label("cut_off_reason"),
            Message.audit_event_id.label("audit_event_id"),
        )
        .join(
            latest_prompt,
            sa.and_(
                latest_prompt.c.conversation_id == Message.conversation_id,
                Message.sequence > latest_prompt.c.sequence,
            ),
        )
        .where(Message.role == "assistant", Message.automation_run_id.is_(None))
        .distinct(Message.conversation_id)
        .order_by(Message.conversation_id, Message.sequence.desc())
        .subquery("la")
    )
    turn_stopped = (
        sa.exists()
        .where(
            AgentTraceEvent.audit_event_id == reply.c.audit_event_id,
            AgentTraceEvent.event_type == TraceEventType.TURN_ERROR.value,
            AgentTraceEvent.payload["code"].astext == "stopped",
        )
        .correlate(reply)
    )
    stmt = (
        select(
            Conversation.id.label("id"),
            Conversation.last_seen_message_id.label("last_seen_message_id"),
            latest_prompt.c.prompt_id,
            latest_prompt.c.turn_status,
            latest_prompt.c.heartbeat_stale,
            reply.c.reply_id,
            reply.c.cut_off_reason,
            AuditEvent.status.label("audit_status"),
            turn_stopped.label("turn_stopped"),
        )
        .select_from(Conversation)
        .outerjoin(latest_prompt, latest_prompt.c.conversation_id == Conversation.id)
        .outerjoin(reply, reply.c.conversation_id == Conversation.id)
        .outerjoin(AuditEvent, AuditEvent.id == reply.c.audit_event_id)
        .where(Conversation.id.in_(ids), Conversation.user_id == user_id)
    )
    rows = (await db.execute(stmt)).all()
    return {row.id: _classify(row) for row in rows}


def with_runner(
    user_id: UUID, activities: dict[UUID, ConversationActivity | None]
) -> dict[UUID, ConversationActivity | None]:
    """Overlay this process's runner: a conversation it is running (or has
    queued) is busy, whatever the rows say (a Continue stores no prompt
    status)."""
    from backend.turns import get_turn_runner

    runner = get_turn_runner()
    return {
        cid: (
            ConversationActivity.BUSY
            if runner.snapshot(user_id, cid).status != "idle"
            else activity
        )
        for cid, activity in activities.items()
    }


async def conversation_activity(
    user_id: UUID, conversation_id: UUID, *, runner: bool = True
) -> ConversationActivity | None:
    """One conversation's activity (``runner``: overlay the process's runner)."""
    async with session() as db:
        result = await activities_for(db, user_id, [conversation_id])
    if runner:
        result = with_runner(user_id, result)
    return result.get(conversation_id)


async def mark_conversation_seen(user_id: UUID, conversation_id: UUID) -> bool:
    """Set the conversation's seen marker (an automation run's messages never
    count). Owner-scoped: False for a conversation that is not the caller's.

    The marker is the conversation's latest reply - or, once the latest turn is
    SETTLED (ended, or dead: a stale heartbeat), its latest message, so a turn
    that ended with no reply is covered too. A turn still queued, running or
    paused is not settled: seeing the conversation then marks the reply before
    it, so the turn's own end lights the dot."""
    async with session() as db:
        owned = (
            await db.execute(
                select(Conversation.id).where(
                    Conversation.id == conversation_id, Conversation.user_id == user_id
                )
            )
        ).scalar_one_or_none()
        if owned is None:
            return False
        prompt = (
            await db.execute(
                select(
                    Message.turn_status,
                    sa.and_(
                        Message.heartbeat_ended.is_(False),
                        Message.heartbeat_at
                        < sa.func.clock_timestamp()
                        - timedelta(seconds=CHAT_TURN_HEARTBEAT_STALE_SECONDS),
                        sa.not_(waiting_clause()),
                    ).label("stale"),
                )
                .where(
                    Message.conversation_id == conversation_id,
                    Message.role == "user",
                    Message.automation_run_id.is_(None),
                )
                .order_by(Message.sequence.desc())
                .limit(1)
            )
        ).first()
        live = prompt is not None and (
            (
                prompt.turn_status in (TurnStatus.QUEUED.value, TurnStatus.RUNNING.value)
                and not prompt.stale
            )
            or prompt.turn_status == TurnStatus.PAUSED.value
        )
        latest = (
            select(Message.id)
            .where(
                Message.conversation_id == Conversation.id,
                Message.automation_run_id.is_(None),
                *([Message.role == "assistant"] if live else []),
            )
            .order_by(Message.sequence.desc())
            .limit(1)
            .scalar_subquery()
        )
        await db.execute(
            update(Conversation)
            .where(Conversation.id == conversation_id, Conversation.user_id == user_id)
            .values(last_seen_message_id=latest)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        return True
