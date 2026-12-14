"""Files in and out of execution-environment sessions: the database half.

The tool dispatch (``backend/environments/dispatch.py``) moves bytes between
the conversation's stored attachments and a sandbox through the runner. This
module is the only place it touches the database for that, and — like
``environment_sessions`` — **every function opens its own session and
commits and closes before it returns**, so no transaction is open while the
runner transfers a file (the lesson).

- ``read_conversation_attachment`` — one attachment's decrypted bytes, only
  when it belongs to the given conversation AND the given user owns that
  conversation (the scope of ``import_attachment`` and of the copy-in).
- ``copied_paths`` / ``record_copy`` — what is already in a session's
  ``/work/in`` (``environment_session_files``): makes the copy-in idempotent
  per (session, attachment) and gives each new file a free name.
- ``persist_delivered_files`` — stores files taken out of a sandbox as
  attachments of a message (a chat reply, or a run's output), origin
  ``sandbox_output``.
- ``copy_attachments_to_message`` — copies stored attachments onto another
  message (an automation run's delivery), ciphertext to ciphertext.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import AttachmentOrigin, StorageBackend
from backend.db.models.conversations import Conversation, Message, MessageAttachment
from backend.db.models.environments import EnvironmentSessionFile
from backend.environments.files import dedupe_name, in_path, sanitize_filename
from backend.services._conversations_persistence import (
    delete_attachment_blobs,
    persist_message_attachments,
    persist_pending_files,
    read_attachment_plaintext,
)
from backend.services._session import session
from backend.storage import build_object_key, get_blob_store_for_backend

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StoredFile:
    """A stored attachment with its bytes."""

    attachment_id: UUID
    filename: str | None
    media_type: str
    data: bytes


@dataclass(frozen=True)
class AttachmentMeta:
    """A stored attachment without its bytes."""

    attachment_id: UUID
    filename: str | None
    media_type: str
    byte_size: int
    origin: str


async def read_conversation_attachment(
    *, conversation_id: UUID, user_id: UUID, attachment_id: UUID
) -> StoredFile | None:
    """The attachment's bytes, or None when it is not an attachment of a
    message in *conversation_id* that *user_id* owns (also when it does not
    exist: the caller cannot tell the two apart). The one scope check of
    ``import_attachment`` and the copy-in; a missing blob file reads as None
    after a warning."""
    async with session() as db:
        att = (
            await db.execute(
                select(MessageAttachment)
                .join(Message, Message.id == MessageAttachment.message_id)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    MessageAttachment.id == attachment_id,
                    Message.conversation_id == conversation_id,
                    Conversation.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        if att is None:
            return None
        try:
            data = await read_attachment_plaintext(db, att, user_id)
        except (FileNotFoundError, OSError):
            logger.warning("attachment %s can no longer be read", attachment_id, exc_info=True)
            return None
        stored = StoredFile(att.id, att.filename, att.media_type, data)
        await db.commit()
        return stored


async def earlier_attachment_metas(
    *, conversation_id: UUID, user_id: UUID, limit: int, exclude_message_id: UUID | None
) -> list[AttachmentMeta]:
    """The newest *limit* attachments of the conversation's user messages
    and delivered replies, oldest first, excluding the message
    *exclude_message_id* (the current turn's, whose files are named
    separately). What ``import_attachment``'s tokens for earlier turns
    refer to."""
    async with session() as db:
        stmt = (
            select(MessageAttachment)
            .join(Message, Message.id == MessageAttachment.message_id)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(Message.conversation_id == conversation_id, Conversation.user_id == user_id)
            .order_by(Message.sequence.desc(), MessageAttachment.created_at.desc())
            .limit(limit)
        )
        if exclude_message_id is not None:
            stmt = stmt.where(Message.id != exclude_message_id)
        rows = (await db.execute(stmt)).scalars().all()
        metas = [
            AttachmentMeta(a.id, a.filename, a.media_type, a.byte_size, a.origin) for a in rows
        ]
        await db.commit()
    metas.reverse()
    return metas


async def message_attachment_ids(message_id: UUID) -> list[UUID]:
    """The ids of a message's attachments in upload order (``created_at``,
    ``id`` — the order ``<attachment:N>`` numbers them in)."""
    async with session() as db:
        ids = (
            (
                await db.execute(
                    select(MessageAttachment.id)
                    .where(MessageAttachment.message_id == message_id)
                    .order_by(MessageAttachment.created_at, MessageAttachment.id)
                )
            )
            .scalars()
            .all()
        )
        await db.commit()
    return list(ids)


async def copied_paths(session_id: UUID) -> dict[UUID, str]:
    """``attachment id -> path`` for every file already copied into the
    session's ``/work/in``."""
    async with session() as db:
        rows = (
            await db.execute(
                select(EnvironmentSessionFile.attachment_id, EnvironmentSessionFile.path).where(
                    EnvironmentSessionFile.session_id == session_id
                )
            )
        ).all()
        await db.commit()
    return {attachment_id: path for attachment_id, path in rows}


async def reserve_copy_path(
    session_id: UUID, attachment_id: UUID, filename: str | None, *, explicit_path: str | None
) -> tuple[str, bool]:
    """Claim a path in the session's ``/work/in`` for *attachment_id* and
    record it. Returns ``(path, newly_claimed)``; ``newly_claimed`` False
    means the attachment was already recorded (``path`` is where it went).

    Without *explicit_path* the name is the sanitised *filename*, de-duplicated
    against the paths already in use (``name (2).dxf``). With one, that exact
    path is claimed, and a path another file of the session holds raises
    ``ValueError``. A claim lost to a racing call retries with a fresh read."""
    for _attempt in range(5):
        async with session() as db:
            existing = (
                await db.execute(
                    select(EnvironmentSessionFile.path).where(
                        EnvironmentSessionFile.session_id == session_id,
                        EnvironmentSessionFile.attachment_id == attachment_id,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None and explicit_path is None:
                await db.commit()
                return existing, False
            used = set(
                (
                    await db.execute(
                        select(EnvironmentSessionFile.path).where(
                            EnvironmentSessionFile.session_id == session_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            if explicit_path is not None:
                if explicit_path in used and explicit_path != existing:
                    await db.commit()
                    raise ValueError(f"{explicit_path} is already used by another imported file")
                if existing is not None:
                    # Already copied once (its record keeps that first path):
                    # an explicit path asks for one more copy, right there.
                    await db.commit()
                    return explicit_path, True
                path = explicit_path
            else:
                name = sanitize_filename(filename, fallback="attachment")
                taken = {p.rsplit("/", 1)[-1] for p in used if p.startswith(in_path(""))}
                path = in_path(dedupe_name(name, taken))
            inserted = (
                await db.execute(
                    pg_insert(EnvironmentSessionFile)
                    .values(session_id=session_id, attachment_id=attachment_id, path=path)
                    .on_conflict_do_nothing()
                    .returning(EnvironmentSessionFile.path)
                )
            ).scalar_one_or_none()
            await db.commit()
            if inserted is not None:
                return inserted, True
    raise ValueError("could not choose a free name in /work/in")


async def forget_copy(session_id: UUID, attachment_id: UUID) -> None:
    """Drop the record of a copy that did not complete, so the next call
    tries it again."""
    async with session() as db:
        row = await db.get(EnvironmentSessionFile, (session_id, attachment_id))
        if row is not None:
            await db.delete(row)
        await db.commit()


async def persist_delivered_files(
    *,
    message_id: UUID,
    user_id: UUID,
    files: list[tuple[bytes, str, str]],
) -> list[AttachmentMeta]:
    """Store *files* — ``(bytes, media_type, name)`` — as attachments of the
    message *message_id*, origin ``sandbox_output``, and return their
    metadata (ids included, for the reply's ``files`` field). Own session."""
    if not files:
        return []
    async with session() as db:
        message = await db.get(Message, message_id)
        if message is None:
            return []
        rows = await persist_message_attachments(
            db, message, files, user_id, origin=AttachmentOrigin.SANDBOX_OUTPUT
        )
        return [AttachmentMeta(a.id, a.filename, a.media_type, a.byte_size, a.origin) for a in rows]


async def store_pending_delivered_files(
    *,
    user_id: UUID,
    conversation_id: UUID,
    files: list[tuple[bytes, str, str]],
) -> list[AttachmentMeta]:
    """Store *files* the turn delivered before it PAUSES as
    pending ``sandbox_output`` attachments of the conversation: encrypted
    exactly as at the end of a turn, bound to no message. The pause's
    checkpoint carries their ids; the attempt that writes the reply adopts
    them (``adopt_pending_delivered_files``). Raises on a failure to store
    (the caller then does not pause). Own session."""
    if not files:
        return []
    async with session() as db:
        rows = await persist_pending_files(
            db,
            user_id=user_id,
            conversation_id=conversation_id,
            files=list(files),
            origin=AttachmentOrigin.SANDBOX_OUTPUT,
        )
        return [AttachmentMeta(a.id, a.filename, a.media_type, a.byte_size, a.origin) for a in rows]


async def load_pending_delivered_files(
    *, user_id: UUID, conversation_id: UUID, attachment_ids: list[UUID]
) -> list[AttachmentMeta]:
    """The still-pending delivered files *attachment_ids* name, in that order -
    only the user's own, of this conversation. One that is gone (deleted, or
    reaped) is left out. Own session."""
    if not attachment_ids:
        return []
    async with session() as db:
        found = {
            r.id: r
            for r in (
                await db.execute(
                    select(MessageAttachment).where(
                        MessageAttachment.id.in_(attachment_ids),
                        MessageAttachment.message_id.is_(None),
                        MessageAttachment.user_id == user_id,
                        MessageAttachment.conversation_id == conversation_id,
                        MessageAttachment.origin == AttachmentOrigin.SANDBOX_OUTPUT.value,
                    )
                )
            )
            .scalars()
            .all()
        }
        await db.commit()
    return [
        AttachmentMeta(r.id, r.filename, r.media_type, r.byte_size, r.origin)
        for i in attachment_ids
        if (r := found.get(i)) is not None
    ]


async def adopt_pending_delivered_files(
    *, message_id: UUID, user_id: UUID, conversation_id: UUID, attachment_ids: list[UUID]
) -> list[AttachmentMeta]:
    """Bind the pending delivered files *attachment_ids* to the message
    *message_id* (the reply, or the stopped / error reply of the turn), in the
    listed order, and return their metadata. Each is claimed by one guarded
    UPDATE (still pending, the user's, of this conversation), so two adopters
    never both get one. Their ``created_at`` is renewed, in order, ahead of the
    files the adopting attempt stores after. Own session."""
    if not attachment_ids:
        return []
    out: list[AttachmentMeta] = []
    async with session() as db:
        message = await db.get(Message, message_id)
        if message is None or message.conversation_id != conversation_id:
            await db.commit()
            return []
        base = datetime.now(UTC)
        for position, attachment_id in enumerate(attachment_ids):
            row = (
                await db.execute(
                    update(MessageAttachment)
                    .where(
                        MessageAttachment.id == attachment_id,
                        MessageAttachment.message_id.is_(None),
                        MessageAttachment.user_id == user_id,
                        MessageAttachment.conversation_id == conversation_id,
                        MessageAttachment.origin == AttachmentOrigin.SANDBOX_OUTPUT.value,
                    )
                    .values(
                        message_id=message_id,
                        created_at=base + timedelta(microseconds=position),
                    )
                    .returning(
                        MessageAttachment.id,
                        MessageAttachment.filename,
                        MessageAttachment.media_type,
                        MessageAttachment.byte_size,
                        MessageAttachment.origin,
                    )
                )
            ).first()
            if row is None:
                logger.warning("delivered file %s is no longer pending; not adopted", attachment_id)
                continue
            out.append(AttachmentMeta(*row))
        await db.commit()
    return out


async def delete_pending_delivered_files(*, user_id: UUID, attachment_ids: list[UUID]) -> None:
    """Delete the user's still-pending delivered files and their blobs (a
    pause that could not be stored: the attempt ends as an error and stores
    them from memory instead). Rows first, committed, then the blobs. Own
    session."""
    if not attachment_ids:
        return
    async with session() as db:
        deleted = (
            await db.execute(
                delete(MessageAttachment)
                .where(
                    MessageAttachment.id.in_(attachment_ids),
                    MessageAttachment.message_id.is_(None),
                    MessageAttachment.user_id == user_id,
                    MessageAttachment.origin == AttachmentOrigin.SANDBOX_OUTPUT.value,
                )
                .returning(MessageAttachment.storage_backend, MessageAttachment.object_key)
            )
        ).all()
        await db.commit()
    await asyncio.to_thread(delete_attachment_blobs, [(r[0], r[1]) for r in deleted])


async def copy_attachments_to_message(
    db: AsyncSession, *, attachment_ids: list[UUID], message_id: UUID, user_id: UUID
) -> list[AttachmentMeta]:
    """Copy stored attachments onto the message *message_id*, ciphertext to
    ciphertext under fresh keys (the way a branched run copies them: the
    owner's key is unchanged, and deleting either message never deletes the
    other's blob). Uses the caller's session (an automation delivery's
    savepoint); does not commit. Sources that cannot be read are skipped
    with a warning."""
    out: list[AttachmentMeta] = []
    base_time = datetime.now(UTC)
    for position, source_id in enumerate(attachment_ids):
        # Only the owner's own attachments: joined to the source message's
        # conversation and its user, never trusted by id alone.
        src = (
            await db.execute(
                select(MessageAttachment)
                .join(Message, Message.id == MessageAttachment.message_id)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(MessageAttachment.id == source_id, Conversation.user_id == user_id)
            )
        ).scalar_one_or_none()
        if src is None:
            continue
        backend = StorageBackend(src.storage_backend)
        new_id = uuid4()
        try:
            if backend == StorageBackend.POSTGRES:
                data, object_key = src.data, None
            else:
                store = get_blob_store_for_backend(backend)
                ciphertext = await asyncio.to_thread(store.get, src.object_key or "")
                data = None
                object_key = await asyncio.to_thread(
                    store.put, build_object_key(user_id, new_id), ciphertext
                )
        except (FileNotFoundError, OSError):
            logger.warning("attachment %s can no longer be read; not copied", source_id)
            continue
        db.add(
            MessageAttachment(
                id=new_id,
                message_id=message_id,
                media_type=src.media_type,
                data=data,
                storage_backend=src.storage_backend,
                object_key=object_key,
                byte_size=src.byte_size,
                filename=src.filename,
                origin=src.origin,
                created_at=base_time + timedelta(microseconds=position),
            )
        )
        out.append(AttachmentMeta(new_id, src.filename, src.media_type, src.byte_size, src.origin))
    return out
