"""Pending attachment uploads.

A file too large for a WebSocket frame (a 32 MiB drawing for an execution
environment) is sent first, on its own, to
``POST /api/conversations/{conversation_id}/attachments`` (or
``POST /api/conversations/attachments`` before the conversation exists). The
route stores it as a PENDING ``message_attachments`` row: owned by the sender,
bound to no message. A chat frame's ``attachment_ids`` then bind pending
uploads to the user message (``bind_pending_uploads``); one that is never
bound is deleted with its blob by ``reap_expired_pending_uploads`` after
``PENDING_UPLOAD_TTL_SECONDS``.

Every function opens its own session and commits before it returns.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import and_, delete, func, or_, select, text, update

from backend.constants import (
    MAX_CONCURRENT_UPLOADS_PER_USER,
    MAX_IMAGES_PER_MESSAGE,
    MAX_PENDING_UPLOADS_PER_USER,
    MEDIA_TYPE_PATTERN,
    PENDING_DELIVERED_FILE_TTL_SECONDS,
    PENDING_UPLOAD_TTL_SECONDS,
)
from backend.db.constants import AttachmentOrigin, TurnStatus
from backend.db.models.conversations import Conversation, Message, MessageAttachment
from backend.services._conversations_persistence import (
    delete_attachment_blobs,
    persist_pending_attachment,
)
from backend.services._session import session
from backend.services.errors import ConflictError, NotFoundError, ServiceError, ValidationError

logger = logging.getLogger(__name__)

_MEDIA_TYPE_RE = re.compile(MEDIA_TYPE_PATTERN)


def normalise_media_type(raw: str | None) -> str:
    """The media type in *raw* (a ``Content-Type`` value): parameters
    dropped, blanks trimmed, lower-cased, and required to be ``type/subtype``
    in the restricted-name alphabet. A missing value is the opaque type.
    ``ValidationError`` for CR, LF or anything that is not a media type."""
    if raw is None or not raw.strip():
        return "application/octet-stream"
    if "\r" in raw or "\n" in raw or "\x00" in raw:
        raise ValidationError("The media type is not valid.")
    base = raw.split(";", 1)[0].strip().lower()
    if not _MEDIA_TYPE_RE.fullmatch(base):
        raise ValidationError("The media type is not valid.")
    return base


# In-process count of each user's uploads being read right now. A body is
# buffered in memory up to its cap, so a user may not have many at once.
_in_flight: dict[UUID, int] = {}


class TooManyUploadsInFlightError(ServiceError):
    """The user already has ``MAX_CONCURRENT_UPLOADS_PER_USER`` uploads under way."""


@asynccontextmanager
async def upload_slot(user_id: UUID) -> AsyncIterator[None]:
    """Hold one of the user's in-flight upload slots for the block, or raise
    ``TooManyUploadsInFlightError`` at once (no queueing)."""
    if _in_flight.get(user_id, 0) >= MAX_CONCURRENT_UPLOADS_PER_USER:
        raise TooManyUploadsInFlightError("Too many files are uploading at once; wait a moment.")
    _in_flight[user_id] = _in_flight.get(user_id, 0) + 1
    try:
        yield
    finally:
        _in_flight[user_id] -= 1
        if _in_flight[user_id] <= 0:
            del _in_flight[user_id]


async def _pending_count(db, user_id: UUID) -> int:
    return (
        await db.execute(
            select(func.count())
            .select_from(MessageAttachment)
            .where(
                MessageAttachment.message_id.is_(None),
                MessageAttachment.user_id == user_id,
                MessageAttachment.origin == AttachmentOrigin.UPLOAD.value,
            )
        )
    ).scalar_one()


async def ensure_pending_room(user_id: UUID) -> None:
    """A cheap early refusal, before the body is read: ``ConflictError`` when
    the user already holds ``MAX_PENDING_UPLOADS_PER_USER`` pending uploads.
    Advisory only — ``store_pending_upload`` re-checks under a per-user lock."""
    async with session() as db:
        held = await _pending_count(db, user_id)
        await db.commit()
    if held >= MAX_PENDING_UPLOADS_PER_USER:
        raise ConflictError(f"Too many files waiting to be sent ({held}); send a message or wait.")


@dataclass(frozen=True)
class PendingUpload:
    attachment_id: UUID
    filename: str | None
    media_type: str
    byte_size: int


async def store_pending_upload(
    *,
    user_id: UUID,
    conversation_id: UUID | None,
    media_type: str,
    filename: str | None,
    data: bytes,
) -> PendingUpload:
    """Store *data* as the caller's pending upload. A conversation, when
    given, must be the caller's (``NotFoundError`` otherwise); a user holds at
    most ``MAX_PENDING_UPLOADS_PER_USER`` pending uploads (``ConflictError``)."""
    async with session() as db:
        if conversation_id is not None:
            conv = await db.get(Conversation, conversation_id)
            if conv is None or conv.user_id != user_id:
                raise NotFoundError("Conversation not found")
        # The count and the insert run under a per-user transaction lock
        # (released by `persist_pending_attachment`'s commit): parallel
        # uploads cannot all pass the check and then all insert.
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"pending-upload:{user_id}"},
        )
        held = await _pending_count(db, user_id)
        if held >= MAX_PENDING_UPLOADS_PER_USER:
            await db.rollback()
            raise ConflictError(
                f"Too many files waiting to be sent ({held}); send a message or wait."
            )
        row = await persist_pending_attachment(
            db,
            user_id=user_id,
            conversation_id=conversation_id,
            data=data,
            media_type=media_type,
            filename=filename,
        )
        return PendingUpload(row.id, row.filename, row.media_type, row.byte_size)


async def validate_pending_uploads(
    user_id: UUID, conversation_id: UUID | None, attachment_ids: list[UUID]
) -> list[PendingUpload]:
    """The pending uploads *attachment_ids* name, in that order, if every one
    is the caller's own, still pending, and either made for *conversation_id*
    or before any conversation existed; and if they stay within
    ``MAX_IMAGES_PER_MESSAGE``. ``ValidationError``
    otherwise (a stranger's id and an unknown id read the same)."""
    ids = list(dict.fromkeys(attachment_ids))
    if len(ids) != len(attachment_ids):
        raise ValidationError("An attachment was listed twice.")
    if len(ids) > MAX_IMAGES_PER_MESSAGE:
        raise ValidationError(
            f"Too many attachments: {len(ids)} provided, "
            f"maximum is {MAX_IMAGES_PER_MESSAGE} per message."
        )
    if not ids:
        return []
    async with session() as db:
        rows = {
            r.id: r
            for r in (
                await db.execute(
                    select(MessageAttachment).where(
                        MessageAttachment.id.in_(ids),
                        MessageAttachment.message_id.is_(None),
                        MessageAttachment.user_id == user_id,
                        MessageAttachment.origin == AttachmentOrigin.UPLOAD.value,
                    )
                )
            )
            .scalars()
            .all()
        }
        await db.commit()
    out: list[PendingUpload] = []
    for attachment_id in ids:
        row = rows.get(attachment_id)
        if row is None or (
            row.conversation_id is not None and row.conversation_id != conversation_id
        ):
            raise ValidationError("An attached file is not available (already sent, or expired).")
        out.append(PendingUpload(row.id, row.filename, row.media_type, row.byte_size))
    return out


async def bind_pending_uploads(
    *, user_id: UUID, conversation_id: UUID, message_id: UUID, attachment_ids: list[UUID]
) -> None:
    """Bind the pending uploads to the user message, in the listed order
    (their ``created_at`` follows the list).
    One statement claims them: a racing second bind of the same id claims
    nothing and raises ``ValidationError``, the first keeps it."""
    if not attachment_ids:
        return
    async with session() as db:
        base = datetime.now(UTC) + timedelta(milliseconds=1)
        claimed = 0
        for position, attachment_id in enumerate(attachment_ids):
            result = await db.execute(
                update(MessageAttachment)
                .where(
                    MessageAttachment.id == attachment_id,
                    MessageAttachment.message_id.is_(None),
                    MessageAttachment.user_id == user_id,
                    MessageAttachment.origin == AttachmentOrigin.UPLOAD.value,
                    (MessageAttachment.conversation_id.is_(None))
                    | (MessageAttachment.conversation_id == conversation_id),
                )
                .values(
                    message_id=message_id,
                    conversation_id=conversation_id,
                    created_at=base + timedelta(microseconds=position),
                )
            )
            claimed += result.rowcount or 0
        if claimed != len(attachment_ids):
            await db.rollback()
            raise ValidationError("An attached file is not available (already sent, or expired).")
        await db.commit()


async def reap_expired_pending_uploads(*, now: datetime | None = None) -> int:
    """Delete pending uploads older than ``PENDING_UPLOAD_TTL_SECONDS`` and
    their blobs (rows first, committed, then the blobs). Returns how many."""
    moment = now or datetime.now(UTC)
    cutoff = moment - timedelta(seconds=PENDING_UPLOAD_TTL_SECONDS)
    # Files a turn delivered before it paused are pending too. They
    # live longer, and never while the conversation has a turn that can still
    # adopt them (paused - a desktop or soft-limit pause has no expiry - queued
    # or running): only a row nothing can adopt any more is reaped.
    live_turn = (
        select(Message.id)
        .where(
            Message.conversation_id == MessageAttachment.conversation_id,
            Message.role == "user",
            Message.turn_status.in_(
                [TurnStatus.PAUSED.value, TurnStatus.QUEUED.value, TurnStatus.RUNNING.value]
            ),
        )
        .exists()
    )
    delivered_cutoff = moment - timedelta(seconds=PENDING_DELIVERED_FILE_TTL_SECONDS)
    expired = and_(
        MessageAttachment.message_id.is_(None),
        or_(
            and_(
                MessageAttachment.origin != AttachmentOrigin.SANDBOX_OUTPUT.value,
                MessageAttachment.created_at < cutoff,
            ),
            and_(
                MessageAttachment.origin == AttachmentOrigin.SANDBOX_OUTPUT.value,
                MessageAttachment.created_at < delivered_cutoff,
                ~live_turn,
            ),
        ),
    )
    async with session() as db:
        ids = (await db.execute(select(MessageAttachment.id).where(expired))).scalars().all()
        if not ids:
            await db.commit()
            return 0
        # Still pending at the moment of the delete: an upload bound to a
        # message between the select above and here is not deleted, and only
        # the blobs of the rows that WERE deleted are removed.
        deleted = (
            await db.execute(
                delete(MessageAttachment)
                .where(MessageAttachment.id.in_(ids), expired)
                .returning(MessageAttachment.storage_backend, MessageAttachment.object_key)
            )
        ).all()
        await db.commit()
    await asyncio.to_thread(delete_attachment_blobs, [(r[0], r[1]) for r in deleted])
    return len(deleted)


async def delete_pending_upload(user_id: UUID, attachment_id: UUID) -> None:
    """Delete the caller's own PENDING upload and its blob (the composer chip
    was removed). The row goes first and is committed, then the blob, the
    reaper's order; no transaction is open across the blob I/O.

    ``NotFoundError`` for anything else: another user's, already bound to a
    message, or no such id — the three read the same, so a caller cannot tell
    whether a row exists."""
    async with session() as db:
        deleted = (
            await db.execute(
                delete(MessageAttachment)
                .where(
                    MessageAttachment.id == attachment_id,
                    MessageAttachment.user_id == user_id,
                    MessageAttachment.message_id.is_(None),
                    MessageAttachment.origin == AttachmentOrigin.UPLOAD.value,
                )
                .returning(MessageAttachment.storage_backend, MessageAttachment.object_key)
            )
        ).all()
        await db.commit()
    if not deleted:
        raise NotFoundError("Attachment not found")
    await asyncio.to_thread(delete_attachment_blobs, [(r[0], r[1]) for r in deleted])


def sandbox_only_in(pending: list[PendingUpload]) -> bool:
    """Whether any of *pending* is a type no model reads."""
    from backend.conversations.attachments import is_sandbox_only_media_type

    return any(is_sandbox_only_media_type(p.media_type) for p in pending)


__all__ = [
    "PendingUpload",
    "bind_pending_uploads",
    "delete_pending_upload",
    "normalise_media_type",
    "reap_expired_pending_uploads",
    "sandbox_only_in",
    "store_pending_upload",
    "validate_pending_uploads",
]
