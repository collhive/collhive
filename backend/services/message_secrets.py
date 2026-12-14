"""The reveal box's secrets of an answer.

A built-in handler that mints a secret (a new webhook automation's trigger secret and
delivery signing secret) never hands it to the model: it puts a ``SecretItem`` on the
turn's ``OutputCollector``, and the model's tool result only says the secret is shown to
the user under the answer. Here is the rest of the channel:

* **Durable the moment it is minted** (``stash``): the items are sealed onto the turn's PROMPT
  row (``secret_items`` with no expiry yet), so a pause, a Stop, a failure, a requeue or a
  crash cannot lose them. Whichever assistant reply ends the turn adopts them
  (``take_pending``, called by ``persist_assistant_message``: the answer, a stop-while-writing
  reply, an error reply, the stopped / expired replies of a paused turn); the expiry starts
  then. A pending row nobody adopted is cleared after the TTL by ``expire``.
* **Stored** with the answer: ``messages.secret_items`` is the items as JSON, encrypted with
  the OWNER's key like ``messages.content`` (``seal``), and ``secret_items_expires_at`` is
  ``MESSAGE_SECRET_TTL_SECONDS`` after the answer. Nothing else holds a value: not the
  answer text, the trace rows, the audit rows, the debug payloads, the logs, the frame.
* **Carried** by the closing ``response`` frame and by a reloaded message as ``public``
  items - id, label and the non-secret details, never the value - so the value never rides a
  frame or the shared bus. The box asks for one value on Reveal (``reveal``), an owner-only
  route: another user's message, an unknown id and an expired item are all the same
  ``NotFoundError``.
* **Dropped** when the employee dismisses an item (``dismiss``) or after the TTL
  (``expire``, the housekeeping pass). The blob is cleared and ``secret_items_expires_at``
  kept: a reload reads "a box was here" (``unavailable``) as "Secret no longer available".
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import MESSAGE_SECRET_MAX_ITEMS, MESSAGE_SECRET_TTL_SECONDS
from backend.db.models.conversations import Conversation, Message
from backend.environments.context import SecretItem
from backend.schemas.conversations import SecretItemOut, SecretValueOut
from backend.services._conversations_crypto import (
    encrypt_message_content,
    try_decrypt_message_content,
)
from backend.services._session import session
from backend.services.errors import NotFoundError

logger = logging.getLogger(__name__)

_NOT_FOUND = "No such secret."


def expiry_from_now() -> datetime:
    return datetime.now(UTC) + timedelta(seconds=MESSAGE_SECRET_TTL_SECONDS)


def public(items: Sequence[SecretItem]) -> list[SecretItemOut]:
    """*items* as a frame carries them: no value."""
    return [
        SecretItemOut(
            id=i.id,
            label=i.label,
            url=i.url,
            auth_mode=i.auth_mode,
            signature_header=i.signature_header,
        )
        for i in items
    ]


async def seal(db: AsyncSession, items: Sequence[SecretItem], user_id: UUID) -> bytes | None:
    """*items* as the column stores them (encrypted with the owner's key), or ``None``."""
    return await _seal_rows(db, _rows(items), user_id)


def _rows(items: Sequence[SecretItem]) -> list[dict[str, Any]]:
    return [
        {
            "id": str(i.id),
            "label": i.label,
            "value": i.value,
            "url": i.url,
            "auth_mode": i.auth_mode,
            "signature_header": i.signature_header,
        }
        for i in items
    ]


async def _seal_rows(db: AsyncSession, rows: list[dict[str, Any]], user_id: UUID) -> bytes | None:
    if not rows:
        return None
    text = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    return await encrypt_message_content(db, text, user_id)


async def _open(db: AsyncSession, blob: bytes, user_id: UUID) -> list[dict[str, Any]]:
    text = await try_decrypt_message_content(db, blob, user_id)
    if text is None:
        raise ValueError("undecryptable")
    return json.loads(text)


def _live(message: Message) -> bool:
    return (
        message.secret_items is not None
        and message.secret_items_expires_at is not None
        and message.secret_items_expires_at > datetime.now(UTC)
    )


async def _turn_prompt(
    db: AsyncSession, conversation_id: UUID, prompt_id: UUID | None = None
) -> Message | None:
    """The prompt a turn is answering: *prompt_id* when given (a reply names its own turn),
    else the conversation's latest user message (what a running tool's turn is answering).
    Never "any prompt with a pending stash": another turn's stash is not this reply's."""
    query = sa.select(Message).where(
        Message.conversation_id == conversation_id, Message.role == "user"
    )
    if prompt_id is not None:
        query = query.where(Message.id == prompt_id)
    else:
        query = query.order_by(Message.sequence.desc()).limit(1)
    return (
        await db.execute(
            query.with_for_update()
            # The stash was written by a session of its own: never trust a copy of the
            # prompt this session loaded earlier in the turn.
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _pending_rows(
    db: AsyncSession, prompts: Sequence[Message], user_id: UUID
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for prompt in prompts:
        if prompt.secret_items is None:
            continue
        try:
            rows.extend(await _open(db, prompt.secret_items, user_id))
        except Exception:
            logger.warning("A turn's pending secrets cannot be read", exc_info=True)
    return rows


async def pending_count(conversation_id: UUID, user_id: UUID) -> int:
    """How many secrets this conversation's running turn has already minted (so a create
    that would overflow the answer's box is refused BEFORE it is made)."""
    async with session() as db:
        prompt = await _turn_prompt(db, conversation_id)
        return len(await _pending_rows(db, [prompt] if prompt else [], user_id))


class BoxFullError(Exception):
    """The turn's reveal box already holds ``MESSAGE_SECRET_MAX_ITEMS`` secrets."""


async def stash(conversation_id: UUID, user_id: UUID, items: Sequence[SecretItem]) -> None:
    """Make *items* durable the moment they are minted: sealed with the owner's key onto the
    turn's prompt row (the conversation's latest user message) in a session of their own,
    added to what the turn already stashed. They stay pending, with no expiry, until a reply
    adopts them (``take_pending``). Raises ``BoxFullError`` past the cap, ``RuntimeError``
    when the conversation has no prompt."""
    async with session() as db:
        prompt = await _turn_prompt(db, conversation_id)
        if prompt is None:
            raise RuntimeError("no prompt to hold the secrets")
        rows = await _pending_rows(db, [prompt], user_id)
        rows.extend(_rows(items))
        if len(rows) > MESSAGE_SECRET_MAX_ITEMS:
            raise BoxFullError
        prompt.secret_items = await _seal_rows(db, rows, user_id)
        prompt.secret_items_expires_at = None
        await db.commit()


async def discard(conversation_id: UUID, user_id: UUID, secret_ids: Sequence[UUID]) -> None:
    """Drop pending secrets again (their automation was deleted before the turn went on)."""
    wanted = {str(i) for i in secret_ids}
    async with session() as db:
        prompt = await _turn_prompt(db, conversation_id)
        if prompt is not None:
            rows = await _pending_rows(db, [prompt], user_id)
            kept = [r for r in rows if r.get("id") not in wanted]
            prompt.secret_items = await _seal_rows(db, kept, user_id)
        await db.commit()


async def take_pending(
    db: AsyncSession, conversation_id: UUID, user_id: UUID, prompt_id: UUID | None
) -> tuple[bytes | None, datetime | None]:
    """What the assistant reply that ends the turn answering *prompt_id* adopts: that
    prompt's stashed secrets, sealed again for the reply, with their expiry (starting now);
    the prompt is cleared. A stash the sweep already cleared leaves a marker on the prompt
    (``secret_items_expires_at`` set, no blob): the reply then carries the same marker, so a
    reload reads "Secret no longer available" instead of nothing. ``(None, None)`` when
    *prompt_id* is ``None`` (a reply that answers no prompt, such as an automation's
    delivery, adopts nothing) or nothing is pending."""
    if prompt_id is None:
        return None, None
    prompt = await _turn_prompt(db, conversation_id, prompt_id)
    if prompt is None or (prompt.secret_items is None and prompt.secret_items_expires_at is None):
        return None, None
    rows = await _pending_rows(db, [prompt], user_id)
    prompt.secret_items = None
    prompt.secret_items_expires_at = None
    blob = await _seal_rows(db, rows, user_id)
    # No blob but a prompt that held a marker: the secrets were swept, the reply says so.
    return blob, expiry_from_now() if blob is not None else datetime.now(UTC)


async def read_public(
    db: AsyncSession, message: Message, user_id: UUID
) -> tuple[list[SecretItemOut], bool]:
    """A stored message's box for a reload: the items still held (no values) and whether a
    box was here whose secrets are gone. A broken record reads as gone, never as an error."""
    if message.secret_items_expires_at is None:
        return [], False
    if not _live(message):
        return [], True
    assert message.secret_items is not None
    try:
        rows = await _open(db, message.secret_items, user_id)
        return [
            SecretItemOut(
                id=UUID(r["id"]),
                label=r["label"],
                url=r.get("url"),
                auth_mode=r.get("auth_mode"),
                signature_header=r.get("signature_header"),
            )
            for r in rows
        ], False
    except Exception:
        logger.warning("A message's stored secrets cannot be read", exc_info=True)
        return [], True


async def _owned_message(
    db: AsyncSession, user_id: UUID, conversation_id: UUID, message_id: UUID
) -> Message:
    """The message, only when it is in the caller's own conversation; else the one
    ``NotFoundError`` (another user's, a wrong conversation, an unknown id)."""
    message = (
        await db.execute(
            sa.select(Message)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(
                Message.id == message_id,
                Message.conversation_id == conversation_id,
                Conversation.user_id == user_id,
            )
            .with_for_update(of=Message)
        )
    ).scalar_one_or_none()
    if message is None:
        raise NotFoundError(_NOT_FOUND)
    return message


async def reveal(
    user_id: UUID, conversation_id: UUID, message_id: UUID, secret_id: UUID
) -> SecretValueOut:
    """One secret's value, for its owner. ``NotFoundError`` for anyone else, for an unknown
    id and for an item that was dismissed or has expired."""
    async with session() as db:
        message = await _owned_message(db, user_id, conversation_id, message_id)
        if not _live(message):
            raise NotFoundError(_NOT_FOUND)
        assert message.secret_items is not None
        try:
            rows = await _open(db, message.secret_items, user_id)
        except Exception:
            logger.warning("A message's stored secrets cannot be read", exc_info=True)
            raise NotFoundError(_NOT_FOUND) from None
        for row in rows:
            if row.get("id") == str(secret_id):
                return SecretValueOut(id=secret_id, value=row["value"])
        raise NotFoundError(_NOT_FOUND)


async def dismiss(user_id: UUID, conversation_id: UUID, message_id: UUID, secret_id: UUID) -> None:
    """Drop one secret for good (the last one clears the blob). ``NotFoundError`` as
    ``reveal``; dismissing what is already gone is not an error for the owner's own
    message (idempotent), but an unknown message is."""
    async with session() as db:
        message = await _owned_message(db, user_id, conversation_id, message_id)
        if message.secret_items is None:
            return
        try:
            rows = await _open(db, message.secret_items, user_id)
        except Exception:
            rows = []
        kept = [r for r in rows if r.get("id") != str(secret_id)]
        if kept:
            text = json.dumps(kept, ensure_ascii=False, separators=(",", ":"))
            message.secret_items = await encrypt_message_content(db, text, user_id)
        else:
            message.secret_items = None
        await db.commit()


async def expire() -> int:
    """Clear the secrets past their TTL (the housekeeping pass); returns the count. The
    expiry stamp stays, so a reload still reads "no longer available". An unadopted stash on
    a prompt (no expiry yet) is cleared only when its turn is over or dead - never while
    the turn is paused, queued or running (a desktop or soft-limit pause, a Retry or
    Continue of an old prompt) - and leaves a marker (``secret_items_expires_at`` set) that
    the reply which finally ends that turn turns into "no longer available"."""
    ttl = timedelta(seconds=MESSAGE_SECRET_TTL_SECONDS)
    async with session() as db:
        adopted = await db.execute(
            sa.update(Message)
            .where(
                Message.secret_items.is_not(None),
                Message.secret_items_expires_at < sa.func.now(),
            )
            .values(secret_items=None)
        )
        stash_dead = sa.or_(
            Message.turn_status.is_(None),
            Message.turn_status == "ended",
            # A turn that claims to run but has not beaten for a day is dead.
            sa.and_(
                Message.turn_status.in_(("queued", "running")),
                sa.func.coalesce(Message.heartbeat_at, Message.created_at) < sa.func.now() - ttl,
            ),
        )
        pending = await db.execute(
            sa.update(Message)
            .where(
                Message.role == "user",
                Message.secret_items.is_not(None),
                Message.secret_items_expires_at.is_(None),
                Message.created_at < sa.func.now() - ttl,
                stash_dead,
            )
            .values(secret_items=None, secret_items_expires_at=sa.func.now())
        )
        await db.commit()
        return (adopted.rowcount or 0) + (pending.rowcount or 0)
