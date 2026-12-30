"""Admin MCP Assistant API (HTTP surface).

GET  /api/admin/agent/conversation     — returns persisted conversation with decrypted messages.
POST /api/admin/agent/reset            — wipes conversation and starts a new one.
POST /api/admin/agent/prompt-improvement — improves the draft in the prompt box (one model
                                         call, nothing stored; the chat policy does not apply).
POST /api/admin/agent/files            — attach a file (multipart ``file``) to the next prompt
                                         the prompt frame then names it in
                                          ``file_ids``. The caller's own conversation only.
GET  /api/admin/agent/files/{id}       — download one of the conversation's files (an attached
                                          one, or one a tool produced); the caller's own only.
DELETE /api/admin/agent/files/{id}     — take a not-yet-sent attachment back.

The agent turn itself moved from SSE (`POST /api/admin/agent`) to a WebSocket
— see `backend/api/admin/agent_ws.py` (`/ws/admin/agent`).
This module keeps only the HTTP-shaped, non-turn endpoints — thinned to a
pure REST adapter: the conversation read (incl. decryption) and
reset live in ``backend.services.admin_chat``.
"""

import logging
from urllib.parse import quote as _quote
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response, status

from backend.api.admin.deps import AdminUser
from backend.api.admin.uploads import read_upload, refused_upload
from backend.api.prompt_improvement import raise_for as _raise_for_improvement
from backend.constants import ADMIN_CHAT_FILE_MAX_BYTES
from backend.environments.files import human_size
from backend.schemas.admin_chat import AdminChatConversationOut, AdminChatFileOut
from backend.schemas.prompt_improvement import (
    AdminPromptImprovementRequest,
    PromptImprovementOut,
)
from backend.services import admin_chat_files, prompt_improvement
from backend.services.admin_chat import (
    get_conversation_with_messages as _get_conversation_service,
)
from backend.services.admin_chat import (
    reset_conversation as _reset_conversation_service,
)
from backend.services.errors import ConflictError, NotFoundError, ValidationError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/agent", tags=["admin-agent"])


# ---------------------------------------------------------------------------
# Conversation read / reset
# ---------------------------------------------------------------------------


@router.post("/prompt-improvement", response_model=PromptImprovementOut)
async def improve_admin_prompt(
    body: AdminPromptImprovementRequest, admin: AdminUser
) -> PromptImprovementOut:
    """Improve the draft in the Studio Assistant's prompt box (admins only). Same result and
    refusals as ``POST /api/prompt-improvement``, without the chat policy and the personas."""
    try:
        return await prompt_improvement.improve_for_admin(admin, body)
    except (
        NotFoundError,
        ConflictError,
        prompt_improvement.PromptImprovementFailedError,
    ) as exc:
        _raise_for_improvement(exc)
        raise  # pragma: no cover - raise_for always raises


@router.get("/conversation", response_model=AdminChatConversationOut)
async def get_admin_conversation(
    admin: AdminUser,
) -> AdminChatConversationOut:
    """Return the admin's persisted conversation (creates an empty one on first call)."""
    return await _get_conversation_service(admin.id)


@router.post("/reset", response_model=AdminChatConversationOut)
async def reset_admin_conversation_endpoint(
    admin: AdminUser,
) -> AdminChatConversationOut:
    """Hard-delete conversation history and start a fresh one."""
    return await _reset_conversation_service(admin.id)


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

_UPLOAD_BODY = {
    "required": True,
    "content": {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["file"],
                "properties": {"file": {"type": "string", "format": "binary"}},
            }
        }
    },
}


def _out(f: admin_chat_files.AdminFile) -> AdminChatFileOut:
    return AdminChatFileOut(
        id=f.id,
        number=f.number,
        token=f.token,
        direction=f.direction,
        name=f.name,
        content_type=f.content_type,
        size=f.size,
        expired=f.expired,
    )


@router.post(
    "/files",
    response_model=AdminChatFileOut,
    status_code=status.HTTP_201_CREATED,
    openapi_extra={"requestBody": _UPLOAD_BODY},
)
async def upload_admin_chat_file(admin: AdminUser, request: Request) -> AdminChatFileOut:
    """Attach a file to the Assistant conversation. Stored encrypted with the admin's key and held
    for a day; the model sees its token, name, type and size, never the bytes."""
    too_large = f"The file is larger than {human_size(ADMIN_CHAT_FILE_MAX_BYTES)}."
    upload = await read_upload(
        request, max_file_bytes=ADMIN_CHAT_FILE_MAX_BYTES, too_large=too_large
    )
    if len(upload.data) > ADMIN_CHAT_FILE_MAX_BYTES:  # within the framing allowance, over the file
        raise refused_upload(status.HTTP_413_CONTENT_TOO_LARGE, "file_too_large", too_large)
    try:
        stored = await admin_chat_files.store_upload(
            admin.id, upload.filename or "file", upload.data, upload.content_type or None
        )
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    return _out(stored)


@router.get(
    "/files/{file_id}",
    response_class=Response,
    responses={200: {"content": {"application/octet-stream": {}}}},
)
async def download_admin_chat_file(file_id: UUID, admin: AdminUser) -> Response:
    try:
        file, data = await admin_chat_files.content(admin.id, file_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    # Always a download, never rendered inline (a file can be HTML or SVG).
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{_quote(file.name)}",
            "X-Content-Type-Options": "nosniff",
            "X-File-Content-Type": file.content_type,
        },
    )


@router.delete("/files/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
async def discard_admin_chat_file(file_id: UUID, admin: AdminUser) -> Response:
    if not await admin_chat_files.discard_upload(admin.id, file_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such attachment")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
