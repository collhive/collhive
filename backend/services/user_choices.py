"""The ``ask_user`` questions of an answer, stored with it.

``messages.user_choices`` holds the finished questions of the turn that wrote
the answer (``backend.agents.resume.user_choice_record``) as JSON, encrypted with
the owner's key like ``messages.content``: the question, the options, and what the
employee chose - their words under Other included. NULL for almost every
message. A reloaded conversation shows each as the collapsed "You chose: ..."
card above the answer.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import TraceEventType
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.schemas.conversations import UserChoiceOut
from backend.services._conversations_crypto import (
    encrypt_message_content,
    try_decrypt_message_content,
)

logger = logging.getLogger(__name__)


async def encrypt_user_choices(
    db: AsyncSession, choices: list[dict[str, Any]] | None, user_id: UUID
) -> bytes | None:
    """*choices* as the column stores them, or ``None`` for none."""
    if not choices:
        return None
    text = json.dumps(choices, ensure_ascii=False, separators=(",", ":"), default=str)
    return await encrypt_message_content(db, text, user_id)


async def read_user_choices(
    db: AsyncSession, blob: bytes | None, user_id: UUID
) -> list[UserChoiceOut]:
    """The stored questions of a message; empty when none, or unreadable (a
    broken record must not stop the conversation from loading)."""
    if blob is None:
        return []
    try:
        # A savepoint (try_decrypt_...): a failed pgcrypto call must not abort
        # the caller's transaction.
        text = await try_decrypt_message_content(db, blob, user_id)
        if text is None:
            raise ValueError("undecryptable")
        return [UserChoiceOut.model_validate(item) for item in json.loads(text)]
    except Exception:
        logger.warning("A message's stored user choices cannot be read", exc_info=True)
        return []


def trace_payload(record: dict[str, Any], prompt_id: UUID | None = None) -> dict[str, Any]:
    """The ``user_choice`` trace row's payload for a finished question
    (``user_choice_record``). Privacy (decision 2026-10-29): what the
    model wrote (question, options) and the labels picked are recorded like any
    tool's; what the employee TYPED under Other is recorded only as its length
    (``other_text_chars``). The text itself lives only in the encrypted
    checkpoint, ``messages.user_choices`` and the model's own history."""
    other = record.get("other_text")
    secret = (
        {
            "secret": True,
            "label": record.get("label"),
            "origin": record.get("origin"),
            "tool": record.get("tool"),
        }
        if record.get("secret")
        else {}
    )
    return {
        **secret,
        "call_id": record.get("call_id", ""),
        # The turn's prompt: a provider may reuse a call id in a later turn.
        "prompt_id": str(prompt_id) if prompt_id is not None else "",
        "question": record["question"],
        "options": record["options"],
        "multiple": record["multiple"],
        "allow_other": record["allow_other"],
        "outcome": record["outcome"],
        "answer": record["answer"],
        # What was typed is never recorded, not even its length, for a secret.
        "other_text_chars": (
            len(other) if isinstance(other, str) and not record.get("secret") else 0
        ),
    }


def audit_summary(record: dict[str, Any]) -> str:
    """The audit step's response summary: the result the model was sent, with
    the typed text reduced to its length (see ``trace_payload``)."""
    if record["outcome"] != "answered":
        return str({"declined": True})
    if record.get("secret"):
        # Label, tool and site only: no value, no length.
        return str(
            {
                "secret": True,
                "label": record.get("label"),
                "tool": record.get("tool"),
                "origin": record.get("origin"),
            }
        )[:500]
    other = record.get("other_text")
    summary: dict[str, Any] = {"answer": record["answer"]}
    if isinstance(other, str) and other:
        summary["other_text_chars"] = len(other)
    return str(summary)[:500]


async def choice_recorded(
    db: AsyncSession, conversation_id: UUID, call_id: str, prompt_id: UUID | None = None
) -> bool:
    """Whether a ``user_choice`` trace row for the question *call_id* of the turn
    whose prompt is *prompt_id* already exists in the conversation: a requeued
    resumed attempt must not write the row (or the audit step) a second time."""
    if not call_id:
        return False
    count = (
        await db.execute(
            select(func.count())
            .select_from(AgentTraceEvent)
            .join(AuditEvent, AuditEvent.id == AgentTraceEvent.audit_event_id)
            .where(
                AuditEvent.conversation_id == conversation_id,
                AgentTraceEvent.event_type == TraceEventType.USER_CHOICE.value,
                AgentTraceEvent.payload["call_id"].astext == call_id,
                func.coalesce(AgentTraceEvent.payload["prompt_id"].astext, "")
                == (str(prompt_id) if prompt_id is not None else ""),
            )
        )
    ).scalar_one()
    return count > 0
