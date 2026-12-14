"""The Admin Assistant's files (``admin_chat_files``, migration 0183).

The panel lets the admin attach files to a prompt, and tools hand files back (an export, a
file a Try it sent). Reuses what chat attachments use rather than inventing: the bytes are
encrypted with the owner's key (``encrypt_attachment_data``), the model sees the
``<attachment:N>`` token with the name, size and type and never the bytes, and a token is
resolved by the tool that uses it, every time.

**Ownership, checked on every use.** A file belongs to one admin AND their one Assistant
conversation (``admin_chat_files.user_id`` / ``conversation_id``). ``resolve`` and ``content``
take the acting admin's id and find the file only through their CURRENT conversation, so another
admin's token, and a token of a conversation that has been reset (its files are deleted with
it), are the same "no such file" - the number alone grants nothing.

**Tokens.** ``N`` is the file's number in the conversation: unique, stable across
turns (an upload made in one turn is usable in a later one). The history the model reads lists the
files of each prompt after its text (``prompt_note``).

**Retention.** The bytes are held ``ADMIN_CHAT_FILE_TTL_SECONDS`` (a day) from the upload or the
tool's output, then ``expire_files`` (the housekeeping pass) drops them; the row stays so the
panel marks the chip expired. A reset deletes everything at once. At most
``ADMIN_CHAT_FILE_MAX_LIVE`` files hold bytes per conversation.

Each function opens a session of its own (the service-layer seam), so none is held across a turn.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import (
    ADMIN_CHAT_FILE_MAX_BYTES,
    ADMIN_CHAT_FILE_MAX_LIVE,
    ADMIN_CHAT_FILE_MAX_PER_PROMPT,
    ADMIN_CHAT_FILE_TTL_SECONDS,
    ATTACHMENT_TOKEN_FORMAT,
)
from backend.conversations.attachments import parse_attachment_token
from backend.db.constants import AdminChatFileDirection
from backend.db.models.admin_chat import AdminChatConversation, AdminChatFile
from backend.environments.files import human_size, sanitize_filename
from backend.environments.sniff import sniff_media_type
from backend.services._admin_chat_persistence import get_or_create_admin_conversation
from backend.services._conversations_crypto import (
    decrypt_attachment_data,
    encrypt_attachment_data,
)
from backend.services._session import session
from backend.services.errors import NotFoundError, ValidationError

#: The Assistant turn running in this context (set by the socket per turn): a file a tool produces
#: is stamped with it, and only that turn's reply (or prompt, if the turn fails) ever takes it.
current_turn: ContextVar[UUID | None] = ContextVar("admin_chat_current_turn", default=None)


@dataclass(frozen=True)
class AdminFile:
    id: UUID
    number: int
    direction: str
    name: str
    content_type: str
    size: int
    message_id: UUID | None
    expires_at: datetime
    #: The bytes were dropped (past retention): the chip stays, the file is gone.
    expired: bool

    @property
    def token(self) -> str:
        return ATTACHMENT_TOKEN_FORMAT.format(self.number)


def _view(row: AdminChatFile) -> AdminFile:
    return AdminFile(
        id=row.id,
        number=row.number,
        direction=row.direction,
        name=row.name,
        content_type=row.content_type,
        size=row.size,
        message_id=row.message_id,
        expires_at=row.expires_at,
        expired=row.data is None,
    )


def _refusal(message: str) -> ValidationError:
    return ValidationError(message)


async def _store(
    user_id: UUID,
    direction: AdminChatFileDirection,
    name: str,
    data: bytes,
    content_type: str | None,
) -> AdminFile:
    if len(data) > ADMIN_CHAT_FILE_MAX_BYTES:
        raise _refusal(f"The file is larger than {human_size(ADMIN_CHAT_FILE_MAX_BYTES)}.")
    async with session() as db:
        conv = await get_or_create_admin_conversation(db, user_id)
        # Serialises the numbering of one conversation's files (two uploads at once).
        await db.execute(
            sa.select(AdminChatConversation.id)
            .where(AdminChatConversation.id == conv.id)
            .with_for_update()
        )
        live = (
            await db.execute(
                sa.select(sa.func.count()).where(
                    AdminChatFile.conversation_id == conv.id, AdminChatFile.data.is_not(None)
                )
            )
        ).scalar_one()
        if live >= ADMIN_CHAT_FILE_MAX_LIVE:
            raise _refusal(
                f"This conversation already holds {ADMIN_CHAT_FILE_MAX_LIVE} files. Reset it, or "
                "wait a day for the older ones to expire."
            )
        number = (
            await db.execute(
                sa.select(sa.func.coalesce(sa.func.max(AdminChatFile.number), 0)).where(
                    AdminChatFile.conversation_id == conv.id
                )
            )
        ).scalar_one() + 1
        row = AdminChatFile(
            conversation_id=conv.id,
            user_id=user_id,
            number=number,
            turn_id=current_turn.get() if direction == AdminChatFileDirection.DOWNLOAD else None,
            direction=direction.value,
            name=sanitize_filename(name, fallback="file"),
            content_type=content_type or sniff_media_type(data),
            size=len(data),
            data=await encrypt_attachment_data(db, data, user_id),
            expires_at=sa.func.now() + timedelta(seconds=ADMIN_CHAT_FILE_TTL_SECONDS),
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return _view(row)


async def store_upload(
    user_id: UUID, name: str, data: bytes, content_type: str | None = None
) -> AdminFile:
    """A file the admin attached (pending until a prompt carries it)."""
    return await _store(user_id, AdminChatFileDirection.UPLOAD, name, data, content_type)


async def store_download(
    user_id: UUID, name: str, data: bytes, content_type: str | None = None
) -> AdminFile:
    """A file a tool produced for the admin (pending until the turn's answer is stored)."""
    return await _store(user_id, AdminChatFileDirection.DOWNLOAD, name, data, content_type)


async def _pending_uploads(
    db: AsyncSession, user_id: UUID, file_ids: Sequence[UUID]
) -> list[AdminChatFile]:
    if len(file_ids) > ADMIN_CHAT_FILE_MAX_PER_PROMPT:
        raise _refusal(f"A prompt can carry at most {ADMIN_CHAT_FILE_MAX_PER_PROMPT} files.")
    if not file_ids:
        return []
    conv = await get_or_create_admin_conversation(db, user_id)
    rows = list(
        (
            await db.execute(
                sa.select(AdminChatFile)
                .where(
                    AdminChatFile.id.in_(set(file_ids)),
                    AdminChatFile.conversation_id == conv.id,
                    AdminChatFile.user_id == user_id,
                    AdminChatFile.direction == AdminChatFileDirection.UPLOAD.value,
                    AdminChatFile.message_id.is_(None),
                    AdminChatFile.data.is_not(None),
                )
                .order_by(AdminChatFile.number)
            )
        )
        .scalars()
        .all()
    )
    if len(rows) != len(set(file_ids)):
        raise _refusal("An attached file is gone or was already sent. Attach it again.")
    return rows


async def validate_uploads(user_id: UUID, file_ids: Sequence[UUID]) -> list[AdminFile]:
    """The admin's pending uploads *file_ids* names, before a prompt is stored with them. A file
    that is not the admin's, not an upload, not pending or expired is refused
    (``ValidationError``) - one message for all of them, so a probe learns nothing."""
    async with session() as db:
        return [_view(r) for r in await _pending_uploads(db, user_id, file_ids)]


async def link_uploads(
    user_id: UUID, message_id: UUID, file_ids: Sequence[UUID]
) -> list[AdminFile]:
    """Attach the admin's pending uploads to the prompt *message_id* (same rules as
    ``validate_uploads``)."""
    async with session() as db:
        rows = await _pending_uploads(db, user_id, file_ids)
        for row in rows:
            row.message_id = message_id
        await db.commit()
        return [_view(r) for r in rows]


def _pending_where(conv_id: UUID, turn_id: UUID | None):
    return (
        AdminChatFile.conversation_id == conv_id,
        AdminChatFile.direction == AdminChatFileDirection.DOWNLOAD.value,
        AdminChatFile.message_id.is_(None),
        AdminChatFile.turn_id.is_(None) if turn_id is None else AdminChatFile.turn_id == turn_id,
    )


async def link_pending_downloads(
    user_id: UUID, turn_id: UUID | None, message_id: UUID
) -> list[AdminFile]:
    """The files THIS turn's tools produced, now attached to *message_id* (its stored answer, or
    its prompt when the turn failed). Another turn's pending files - another tab's, or a turn
    that is still running - are never touched."""
    async with session() as db:
        conv = await get_or_create_admin_conversation(db, user_id)
        rows = list(
            (
                await db.execute(
                    sa.select(AdminChatFile)
                    .where(*_pending_where(conv.id, turn_id))
                    .order_by(AdminChatFile.number)
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            row.message_id = message_id
        await db.commit()
        return [_view(r) for r in rows]


async def pending_downloads(user_id: UUID, turn_id: UUID | None = None) -> list[AdminFile]:
    """The files *turn_id*'s tools have produced that no reply carries yet."""
    async with session() as db:
        conv = await get_or_create_admin_conversation(db, user_id)
        rows = (
            (
                await db.execute(
                    sa.select(AdminChatFile)
                    .where(*_pending_where(conv.id, turn_id))
                    .order_by(AdminChatFile.number)
                )
            )
            .scalars()
            .all()
        )
        return [_view(r) for r in rows]


async def free_slots(user_id: UUID) -> int:
    """How many more files the admin's conversation can hold."""
    async with session() as db:
        conv = await get_or_create_admin_conversation(db, user_id)
        live = (
            await db.execute(
                sa.select(sa.func.count()).where(
                    AdminChatFile.conversation_id == conv.id, AdminChatFile.data.is_not(None)
                )
            )
        ).scalar_one()
        return max(ADMIN_CHAT_FILE_MAX_LIVE - live, 0)


async def files_of_messages(
    db: AsyncSession, conversation_id: UUID, message_ids: Sequence[UUID]
) -> dict[UUID, list[AdminFile]]:
    """The files of each of *message_ids*, oldest first (the conversation read, the history)."""
    if not message_ids:
        return {}
    rows = (
        (
            await db.execute(
                sa.select(AdminChatFile)
                .where(
                    AdminChatFile.conversation_id == conversation_id,
                    AdminChatFile.message_id.in_(list(message_ids)),
                )
                .order_by(AdminChatFile.number)
            )
        )
        .scalars()
        .all()
    )
    out: dict[UUID, list[AdminFile]] = {}
    for row in rows:
        out.setdefault(row.message_id, []).append(_view(row))
    return out


async def discard_upload(user_id: UUID, file_id: UUID) -> bool:
    """Remove a pending upload the admin took back off the composer (``False``: not theirs, or
    already sent)."""
    async with session() as db:
        conv = await get_or_create_admin_conversation(db, user_id)
        result = await db.execute(
            sa.delete(AdminChatFile).where(
                AdminChatFile.id == file_id,
                AdminChatFile.conversation_id == conv.id,
                AdminChatFile.user_id == user_id,
                AdminChatFile.direction == AdminChatFileDirection.UPLOAD.value,
                AdminChatFile.message_id.is_(None),
            )
        )
        await db.commit()
        return bool(result.rowcount)


_GONE = "No such file in this conversation"


async def _load(db: AsyncSession, user_id: UUID, *where) -> AdminChatFile:
    conv = await get_or_create_admin_conversation(db, user_id)
    row = (
        await db.execute(
            sa.select(AdminChatFile).where(
                AdminChatFile.conversation_id == conv.id, AdminChatFile.user_id == user_id, *where
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(_GONE)
    return row


def _expired(row: AdminChatFile) -> str:
    return (
        f"{row.name} ({ATTACHMENT_TOKEN_FORMAT.format(row.number)}) is past its retention "
        "and was removed. Ask the admin to attach it again."
    )


def _unknown_token(token: str) -> str:
    return (
        f"{token} names no file in this conversation. The files are listed after the "
        "admin's messages."
    )


async def _read(db: AsyncSession, user_id: UUID, row: AdminChatFile) -> tuple[AdminFile, bytes]:
    if row.data is None:
        raise NotFoundError(_expired(row))
    return _view(row), await decrypt_attachment_data(db, bytes(row.data), user_id)


async def resolve(user_id: UUID, token: str) -> tuple[AdminFile, bytes]:
    """The file an ``<attachment:N>`` *token* names in the admin's own conversation, with its
    bytes. ``NotFoundError`` (its message is for the model) for a token that is malformed, names
    no file of THIS admin's CURRENT conversation, or whose bytes expired."""
    number = parse_attachment_token(token)
    if number is None:
        raise NotFoundError(f"{token!r} is not an <attachment:N> token.")
    async with session() as db:
        try:
            row = await _load(db, user_id, AdminChatFile.number == number)
        except NotFoundError:
            raise NotFoundError(_unknown_token(token)) from None
        return await _read(db, user_id, row)


async def lookup(user_id: UUID, token: str) -> AdminFile:
    """Like ``resolve`` without the bytes (a confirm card names a file; the handler reads it)."""
    number = parse_attachment_token(token)
    if number is None:
        raise NotFoundError(f"{token!r} is not an <attachment:N> token.")
    async with session() as db:
        try:
            row = await _load(db, user_id, AdminChatFile.number == number)
        except NotFoundError:
            raise NotFoundError(_unknown_token(token)) from None
        if row.data is None:
            raise NotFoundError(_expired(row))
        return _view(row)


async def content(user_id: UUID, file_id: UUID) -> tuple[AdminFile, bytes]:
    """One file by id, for the download route; same ownership rule as ``resolve``."""
    async with session() as db:
        row = await _load(db, user_id, AdminChatFile.id == file_id)
        return await _read(db, user_id, row)


async def expire_files() -> int:
    """Drop the bytes of files past their retention (the housekeeping pass); returns the count."""
    async with session() as db:
        result = await db.execute(
            sa.update(AdminChatFile)
            .where(AdminChatFile.expires_at < sa.func.now(), AdminChatFile.data.is_not(None))
            .values(data=None)
        )
        await db.commit()
        return result.rowcount or 0


def prompt_note(files: Sequence[AdminFile]) -> str:
    """The lines the model reads after a prompt that carries files: each token with the name,
    type and size. The bytes never go to the model."""
    if not files:
        return ""
    lines = [
        f"{f.token} {f.name} ({f.content_type}, {human_size(f.size)})"
        + (" - expired" if f.expired else "")
        for f in files
    ]
    return (
        "\n\n[The admin attached "
        + ("a file" if len(files) == 1 else f"{len(files)} files")
        + ". Pass a file's token where a tool asks for a file; you cannot read its content.]\n"
        + "\n".join(lines)
    )
