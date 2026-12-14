"""The composer's prompt history: the caller's own sent prompts,
across all their conversations, scoped to the persona(s) selected in the composer.

*Which persona a prompt ran under* is the one that answered it, the same source the
client's ``Turn.persona`` uses: the ``persona_id`` of the ``group_routed`` trace
row of the audit event linked to the first assistant message after the prompt. The same
row carries an invoked ``skill_id`` (reason ``skill_invoked``). A prompt with no
assistant reply yet, or none that was routed, has no persona and is not listed.

Messages are encrypted with the owner's key, so a search decrypts. The cost is bounded
by candidates: the caller's newest ``PROMPT_HISTORY_SCAN_LIMIT`` prompts (across ALL
personas) are picked first, each one's routing is looked up by index, and only those that
ran under a selected persona are decrypted.
Automation prompts (``automation_run_id`` set; empty ``userText``) are skipped.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, or_, select, true
from sqlalchemy.orm import aliased

from backend.constants import (
    PERSONA_SELECTION_UNAVAILABLE_DETAIL,
    PROMPT_HISTORY_SCAN_LIMIT,
)
from backend.db.constants import TraceEventType
from backend.db.models.conversations import Conversation, Message
from backend.db.models.governance import AgentTraceEvent
from backend.schemas.conversations import PromptHistoryItem, PromptHistoryOut
from backend.services._conversations_crypto import try_decrypt_many
from backend.services._conversations_personas import resolve_validated_persona_selection
from backend.services._session import session
from backend.services.errors import ValidationError


def _as_uuid(value: object) -> UUID | None:
    try:
        return UUID(str(value)) if value else None
    except ValueError:
        return None


async def list_prompt_history(
    user_id: UUID, persona_ids: list[UUID], *, query: str, limit: int
) -> PromptHistoryOut:
    """The caller's prompts that ran under any of *persona_ids*, newest first, whose text
    contains *query* (case-insensitive; blank = all), identical texts collapsed to the newest.

    ``ValidationError`` (422) when a persona is not one the caller may use."""
    async with session() as db:
        personas = await resolve_validated_persona_selection(db, user_id, persona_ids)
        if not personas:
            raise ValidationError(PERSONA_SELECTION_UNAVAILABLE_DETAIL)

        # The bound is real: the caller's newest SCAN+1 candidate prompts (across every
        # persona) are picked FIRST; the routing is then looked up once per candidate, by
        # the (audit_event_id, sequence) index, and only then filtered on persona.
        cand = (
            select(
                Message.id.label("id"),
                Message.conversation_id.label("conversation_id"),
                Message.content.label("content"),
                Message.created_at.label("created_at"),
                Message.sequence.label("sequence"),
                func.row_number()
                .over(order_by=(Message.created_at.desc(), Message.sequence.desc()))
                .label("rn"),
            )
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(
                Conversation.user_id == user_id,
                Message.role == "user",
                Message.automation_run_id.is_(None),
            )
            .order_by(Message.created_at.desc(), Message.sequence.desc())
            .limit(PROMPT_HISTORY_SCAN_LIMIT + 1)
            .cte("cand")
        )
        answer = aliased(Message)
        later_user = aliased(Message)
        # The next prompt of the conversation: a reply after it answers THAT one.
        next_prompt = (
            select(func.min(later_user.sequence))
            .where(
                later_user.conversation_id == cand.c.conversation_id,
                later_user.role == "user",
                later_user.sequence > cand.c.sequence,
            )
            .correlate(cand)
            .scalar_subquery()
        )
        # The latest reply of the prompt's range that was routed: the client's latest attempt
        # (a first attempt that failed before routing, or went to another persona, is superseded).
        routing = (
            select(AgentTraceEvent.payload.label("payload"))
            .select_from(answer)
            .join(AgentTraceEvent, AgentTraceEvent.audit_event_id == answer.audit_event_id)
            .where(
                answer.conversation_id == cand.c.conversation_id,
                answer.role == "assistant",
                answer.sequence > cand.c.sequence,
                or_(next_prompt.is_(None), answer.sequence < next_prompt),
                AgentTraceEvent.event_type == TraceEventType.GROUP_ROUTED.value,
            )
            .order_by(answer.sequence.desc(), AgentTraceEvent.sequence)
            .limit(1)
            .lateral("routing")
        )
        rows = (
            await db.execute(
                select(
                    cand.c.id,
                    cand.c.conversation_id,
                    cand.c.content,
                    cand.c.created_at,
                    routing.c.payload.label("routed"),
                )
                .select_from(cand)
                .join(routing, true())
                .where(
                    cand.c.rn <= PROMPT_HISTORY_SCAN_LIMIT,
                    routing.c.payload["persona_id"].astext.in_([str(p.id) for p in personas]),
                )
                .order_by(cand.c.created_at.desc(), cand.c.sequence.desc())
            )
        ).all()
        # More candidates than the cap exist (older prompts were not looked at).
        truncated = (
            await db.execute(select(func.count()).select_from(cand))
        ).scalar_one() > PROMPT_HISTORY_SCAN_LIMIT
        texts = await try_decrypt_many(db, [r.content for r in rows], user_id)

    needle = query.strip().casefold()
    seen: set[str] = set()
    items: list[PromptHistoryItem] = []
    for row, text in zip(rows, texts, strict=True):
        if text is None or not text.strip():
            continue
        if needle and needle not in text.casefold():
            continue
        if text in seen:
            continue
        seen.add(text)
        routed_payload = row.routed or {}
        persona_id = _as_uuid(routed_payload.get("persona_id"))
        if persona_id is None:
            continue
        items.append(
            PromptHistoryItem(
                message_id=row.id,
                conversation_id=row.conversation_id,
                text=text,
                persona_id=persona_id,
                skill_id=(
                    _as_uuid(routed_payload.get("skill_id"))
                    if routed_payload.get("reason") == "skill_invoked"
                    else None
                ),
                sent_at=row.created_at,
            )
        )
        if len(items) >= limit:
            break
    return PromptHistoryOut(items=items, truncated=truncated)
