"""The "Save as a skill" / "Automate this" chip of an answer, stored with it.

``messages.save_as_suggestion`` holds the turn's last ``suggest_save_as`` call as JSON
``{"kind", "request"}``, encrypted with the owner's key like ``messages.content``. NULL for
almost every message. A reload shows the chip only on the conversation's latest message;
the employee's x clears the stored value for good (``dismiss``).
"""

from __future__ import annotations

import json
import logging
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models.conversations import Conversation, Message
from backend.schemas.conversations import SaveAsSuggestionOut
from backend.services._conversations_crypto import encrypt_message_content
from backend.services._session import session
from backend.services.errors import NotFoundError

logger = logging.getLogger(__name__)

_NOT_FOUND = "Message not found"


async def encrypt_save_as(
    db: AsyncSession, suggestion: dict[str, Any] | None, user_id: UUID
) -> bytes | None:
    """*suggestion* as the column stores it, or ``None`` for none."""
    if not suggestion:
        return None
    text = json.dumps(
        {"kind": suggestion["kind"], "request": suggestion["request"]},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return await encrypt_message_content(db, text, user_id)


def parse_save_as(text: str | None) -> SaveAsSuggestionOut | None:
    """The chip from its decrypted JSON; ``None`` when absent or unreadable (a broken
    record must not stop the conversation from loading)."""
    if text is None:
        return None
    try:
        return SaveAsSuggestionOut.model_validate(json.loads(text))
    except Exception:
        logger.warning("A message's stored save-as suggestion cannot be read", exc_info=True)
        return None


async def dismiss(user_id: UUID, conversation_id: UUID, message_id: UUID) -> None:
    """Clear the chip of one message for good. Owner only: another user's message, a wrong
    conversation and an unknown id are the same ``NotFoundError``. Idempotent."""
    async with session() as db:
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
        if message.save_as_suggestion is not None:
            message.save_as_suggestion = None
            await db.commit()
