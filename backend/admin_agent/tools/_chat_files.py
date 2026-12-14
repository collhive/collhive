"""The Admin Assistant tools' side of the conversation's files.

A tool never sees a file's bytes through the model: it is handed a token (``<attachment:N>``)
and resolves it HERE, every time, against the acting admin's own conversation
(``backend.services.admin_chat_files``). A file it produces is stored as a download for the panel;
the model gets back the token, name, size and type only.
"""

from __future__ import annotations

from typing import Any

from backend.environments.files import human_size
from backend.services import admin_chat_files
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError


async def attached_file_meta(
    actor: Actor, token: str, *, max_bytes: int | None = None, what: str = "file"
) -> admin_chat_files.AdminFile:
    """The admin's own attached file *token* names, without its bytes (for a confirm card).
    ``ValidationError`` (the model reads it) for a token that names no file of this admin's
    conversation, an expired file, or one over *max_bytes*."""
    try:
        meta = await admin_chat_files.lookup(actor.id, token)
    except NotFoundError as exc:
        raise ValidationError(str(exc)) from exc
    if max_bytes is not None and meta.size > max_bytes:
        raise ValidationError(
            f"{meta.name} ({human_size(meta.size)}) is larger than {human_size(max_bytes)}, the "
            f"most a {what} can be."
        )
    return meta


async def attached_file(
    actor: Actor, token: str, *, max_bytes: int | None = None, what: str = "file"
) -> tuple[admin_chat_files.AdminFile, bytes]:
    """The admin's own attached file and its bytes (same refusals as ``attached_file_meta``)."""
    await attached_file_meta(actor, token, max_bytes=max_bytes, what=what)
    try:
        return await admin_chat_files.resolve(actor.id, token)
    except NotFoundError as exc:
        raise ValidationError(str(exc)) from exc


async def deliver(
    actor: Actor, name: str, data: bytes, content_type: str | None = None
) -> dict[str, Any]:
    """Store *data* as a download for the admin's panel and describe it for the model: token,
    name, size, type - never the bytes."""
    stored = await admin_chat_files.store_download(actor.id, name, data, content_type)
    return {
        "token": stored.token,
        "name": stored.name,
        "size": stored.size,
        "content_type": stored.content_type,
        "delivered": "The admin's panel shows it as a download under this answer.",
    }
