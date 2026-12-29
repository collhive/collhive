"""Secrets the employee typed into an ``ask_user`` secret question, for the turn that asked.

A secret question (``backend.builtin_tools.ask_user``) takes a value the model must never see: a
password, a one-time code. The employee types it into a masked field; it is delivered to ONE tool of
the same turn, which uses it, and goes when the turn ends. This module is the store and the rest of
its life; ``backend.environments.secret_inputs`` is the swap at dispatch.

* **Sealed the moment it is typed** (``seal_in``): each value is one row ``{id, value, tool,
  server_id, origin, call_id, given_at}`` of ``messages.secret_answers`` on the turn's PROMPT row,
  sealed with the OWNER's key like ``messages.content``. Nothing else holds the value: the
  checkpoint and ``messages.user_choices`` hold ``secret:N`` and the question's metadata, the
  trace and audit rows the label, tool and origin, the model ``{secret: "secret:N", ...}``.
* **Used** through ``read``: a placeholder resolves only against the rows of THIS conversation's
  prompt for THIS turn. A cleared row is gone: "that secret is no longer available".
* **One turn** (decision 2026-12-29): the column is cleared whenever the turn ends in any way - an
  answer, Stop, an error or the stopped reply, an expired pause, a requeue that fails - by the
  writer that ends it (``clear_statement`` is part of the same UPDATE); a pause inside the turn (a
  tool card, another question) keeps it. ``expire`` (the housekeeping pass) is the backstop: it
  clears any prompt still holding values whose turn is over or dead, by the rule of the reveal
  box's unadopted secrets. It also drops any single value older than
  ``ASK_USER_SECRET_MAX_AGE_SECONDS`` (a turn paused for long keeps no value past it; ``read``
  already refuses it). A Retry or Continue of the turn starts without them.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import ASK_USER_SECRET_MAX_AGE_SECONDS, MESSAGE_SECRET_TTL_SECONDS
from backend.db.constants import TurnStatus
from backend.db.models.conversations import Conversation, Message
from backend.services._conversations_crypto import (
    encrypt_message_content,
    try_decrypt_message_content,
)
from backend.services._session import session

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TurnSecret:
    """One value the employee typed this turn. ``value`` is kept out of ``repr`` so a log line or a
    failed assertion cannot print it."""

    id: int
    value: str = field(repr=False)
    #: The tool that may use it (its own name on the server) and the server it belongs to.
    tool: str
    server_id: str
    origin: str | None
    #: The ``ask_user`` call that asked for it.
    call_id: str
    #: When it was typed (UTC, ISO-8601): a value never outlives its maximum age.
    given_at: str = ""

    def too_old(self, now: datetime | None = None) -> bool:
        try:
            given = datetime.fromisoformat(self.given_at)
        except ValueError:
            return True  # no readable stamp: not trusted
        age = (now or datetime.now(UTC)) - given
        return age > timedelta(seconds=ASK_USER_SECRET_MAX_AGE_SECONDS)

    def to_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "value": self.value,
            "tool": self.tool,
            "server_id": self.server_id,
            "origin": self.origin,
            "call_id": self.call_id,
            "given_at": self.given_at,
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> TurnSecret:
        return cls(
            id=int(row["id"]),
            value=str(row["value"]),
            tool=str(row["tool"]),
            server_id=str(row.get("server_id") or ""),
            origin=row.get("origin"),
            call_id=str(row.get("call_id") or ""),
            given_at=str(row.get("given_at") or ""),
        )


def clear_statement() -> dict[str, None]:
    """The ``values`` to add to any UPDATE that ends a turn: the sealed secrets go with it."""
    return {"secret_answers": None}


async def _open(db: AsyncSession, blob: bytes | None, user_id: UUID) -> list[TurnSecret]:
    if blob is None:
        return []
    text = await try_decrypt_message_content(db, blob, user_id)
    if text is None:
        raise ValueError("undecryptable")
    return [TurnSecret.from_row(r) for r in json.loads(text)]


async def _seal(db: AsyncSession, secrets: Sequence[TurnSecret], user_id: UUID) -> bytes | None:
    if not secrets:
        return None
    text = json.dumps([s.to_row() for s in secrets], ensure_ascii=False, separators=(",", ":"))
    return await encrypt_message_content(db, text, user_id)


async def _prompt(
    db: AsyncSession, conversation_id: UUID, prompt_id: UUID, *, lock: bool = False
) -> Message | None:
    query = sa.select(Message).where(
        Message.id == prompt_id,
        Message.conversation_id == conversation_id,
        Message.role == "user",
    )
    if lock:
        query = query.with_for_update()
    return (await db.execute(query.execution_options(populate_existing=True))).scalar_one_or_none()


async def seal_in(
    db: AsyncSession,
    conversation_id: UUID,
    prompt_id: UUID,
    user_id: UUID,
    *,
    value: str,
    tool: str,
    server_id: str,
    origin: str | None,
    call_id: str,
) -> int | None:
    """Seal one typed *value* onto the turn's prompt row in the CALLER's transaction (the one that
    claims the answer, so a value is never sealed for an answer that was refused). Returns its
    number (the ``N`` of ``secret:N``), or ``None`` when the conversation has no such prompt."""
    prompt = await _prompt(db, conversation_id, prompt_id, lock=True)
    if prompt is None:
        return None
    held = await _open(db, prompt.secret_answers, user_id)
    number = max((s.id for s in held), default=0) + 1
    held.append(
        TurnSecret(
            id=number,
            value=value,
            tool=tool,
            server_id=server_id,
            origin=origin,
            call_id=call_id,
            given_at=datetime.now(UTC).isoformat(),
        )
    )
    prompt.secret_answers = await _seal(db, held, user_id)
    return number


async def read(
    conversation_id: UUID, prompt_id: UUID | None, user_id: UUID
) -> dict[int, TurnSecret]:
    """The secrets this turn holds, by number: only those of the conversation's own prompt
    *prompt_id*. Empty for a turn with none, one that ended, no prompt (an automation) or a row that
    cannot be read (it never raises: a broken record is "gone")."""
    if prompt_id is None:
        return {}
    async with session() as db:
        prompt = await _prompt(db, conversation_id, prompt_id)
        if prompt is None or prompt.secret_answers is None:
            return {}
        try:
            # A value past its age is gone, whatever the turn is doing.
            return {
                s.id: s for s in await _open(db, prompt.secret_answers, user_id) if not s.too_old()
            }
        except Exception:
            logger.warning("A turn's typed secrets cannot be read", exc_info=True)
            return {}


async def count(conversation_id: UUID, prompt_id: UUID | None, user_id: UUID) -> int:
    """How many secrets this turn holds."""
    return len(await read(conversation_id, prompt_id, user_id))


async def clear(prompt_id: UUID) -> None:
    """Drop whatever the prompt's turn held (the turn is over)."""
    async with session() as db:
        await db.execute(
            sa.update(Message).where(Message.id == prompt_id).values(**clear_statement())
        )
        await db.commit()


async def expire() -> int:
    """The housekeeping backstop: clear every prompt still holding values whose turn is over
    (``turn_status`` unset or ``ended``) or dead (it claims to run but has not beaten for a day,
    the rule of the reveal box's unadopted secrets). Never a paused, queued or live running turn.
    Returns how many prompts were cleared."""
    ttl = timedelta(seconds=MESSAGE_SECRET_TTL_SECONDS)
    async with session() as db:
        dead = sa.or_(
            Message.turn_status.is_(None),
            Message.turn_status == TurnStatus.ENDED.value,
            sa.and_(
                Message.turn_status.in_((TurnStatus.QUEUED.value, TurnStatus.RUNNING.value)),
                sa.func.coalesce(Message.heartbeat_at, Message.created_at) < sa.func.now() - ttl,
            ),
        )
        result = await db.execute(
            sa.update(Message)
            .where(Message.role == "user", Message.secret_answers.is_not(None), dead)
            .values(**clear_statement())
        )
        cleared = result.rowcount or 0
        # The age cap: a turn still paused keeps its fresh values and loses the old ones.
        held = await db.execute(
            sa.select(Message.id, Message.conversation_id, Message.secret_answers).where(
                Message.role == "user", Message.secret_answers.is_not(None)
            )
        )
        for prompt_id, conversation_id, blob in held.all():
            owner = await db.scalar(
                sa.select(Conversation.user_id).where(Conversation.id == conversation_id)
            )
            if owner is None:
                continue
            try:
                kept = [s for s in await _open(db, blob, owner) if not s.too_old()]
                every = await _open(db, blob, owner)
            except Exception:
                logger.warning("A turn's typed secrets cannot be read", exc_info=True)
                kept, every = [], [None]
            if len(kept) != len(every):
                # Conditional on the blob read above: a turn that ended (cleared) or a newer seal
                # in the meantime changes it, and then nothing is written back.
                rewritten = await db.execute(
                    sa.update(Message)
                    .where(Message.id == prompt_id, Message.secret_answers == blob)
                    .values(secret_answers=await _seal(db, kept, owner))
                )
                cleared += rewritten.rowcount or 0
        await db.commit()
        return cleared
