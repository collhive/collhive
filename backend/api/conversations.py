"""User-facing conversation routes.

Thin transport adapter: every handler below resolves the caller,
delegates to ``backend/services/conversations.py``, and translates the service's
domain errors (``NotFoundError`` -> 404; the persona re-pick's
``ConflictError`` -> 409 and ``ValidationError`` -> 422). No queries, no ORM, no decryption here.

The ownership rule ("a user sees only their own conversations") deliberately
lives in the service rather than being repeated per handler — it used to be
written out four times in this file, which is four chances for a new endpoint to
omit it.
"""

import re
from collections.abc import Iterator
from datetime import datetime
from typing import Annotated
from urllib.parse import quote, unquote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse

from backend.agents.resume import choice_secret_out
from backend.auth.dual import get_current_user_dual
from backend.constants import (
    ALLOWED_DOCUMENT_MEDIA_TYPES,
    ALLOWED_IMAGE_MEDIA_TYPES,
    ATTACHMENT_DOWNLOAD_CSP,
    ATTACHMENT_DOWNLOAD_SAFE_MEDIA_TYPES,
    CONVERSATION_GROUP_DEFAULT_LIMIT,
    CONVERSATION_GROUP_MAX_LIMIT,
    CONVERSATION_GROUP_PAGE_SIZE,
    ENVIRONMENT_ATTACHMENT_MAX_BYTES,
    MAX_CONVERSATION_DRAFT_LENGTH,
    MAX_DOCUMENT_BYTES,
    MAX_IMAGE_BYTES,
    PROMPT_HISTORY_DEFAULT_LIMIT,
    PROMPT_HISTORY_MAX_LIMIT,
    PROMPT_HISTORY_MAX_PERSONAS,
    PROMPT_HISTORY_MAX_QUERY_LENGTH,
    UPLOAD_FILENAME_HEADER,
)
from backend.conversations.attachments import is_sandbox_only_media_type
from backend.db.constants import TurnWaitReason
from backend.environments.files import sanitize_filename
from backend.environments.sniff import is_inline_safe, sniff_media_type
from backend.schemas.conversations import (
    ActiveTurnChoiceOut,
    ActiveTurnOut,
    ActiveTurnQuestionOut,
    AnswerCheckOut,
    BranchFromAnswerRequest,
    BranchFromRunRequest,
    BranchFromRunResult,
    ConversationDetail,
    ConversationDraftIn,
    ConversationDraftOut,
    ConversationGroup,
    ConversationGroupPage,
    ConversationPatch,
    ConversationPersonasResult,
    ConversationPersonasUpdate,
    ConversationSummary,
    ConversationSummaryTextOut,
    DeleteAllResult,
    DeleteGroupResult,
    MessagePatchIn,
    PromptHistoryOut,
    SecretValueOut,
    UploadedAttachment,
    UserChoiceOptionOut,
    UserChoiceSecretOut,
)
from backend.schemas.usage import ConversationUsageOut
from backend.services import answer_checks, message_secrets, prompt_history, save_as_suggestion
from backend.services import attachment_uploads as uploads
from backend.services import conversation_groups as groups_svc
from backend.services import conversations as svc
from backend.services.active_turns import read_live_turn
from backend.services.actor import Actor
from backend.services.chat_turn import conversation_files_allowed
from backend.services.conversation_activity import mark_conversation_seen
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.paused_turns import active_confirm, read_paused_turn
from backend.services.turn_queue import queued_wait_reason, requeue_dead_turns
from backend.services.usage_boxes import NO_USAGE, UsageBoxes
from backend.services.usage_view import visibility_of
from backend.turns import get_turn_runner
from backend.turns.frames import seen_frame
from backend.turns.queue_events import announce_dead_turns

router = APIRouter(prefix="/api/conversations", tags=["conversations"])


async def _caller_id(actor: Actor = Depends(get_current_user_dual)) -> UUID:
    """The caller's id, and nothing else.

    `get_current_user_dual` returns a frozen `Actor`; the
    conversations service is user-scoped and never branches on role, so only
    the id crosses into it. Deliberately a named function rather than a lambda
    dependency — FastAPI resolves this signature's own `Depends` default, and
    that resolution is worth being able to read.
    """
    return actor.id


CallerId = Annotated[UUID, Depends(_caller_id)]


async def _usage_visibility(actor: Actor = Depends(get_current_user_dual)) -> UsageBoxes:
    """What the caller may see of usage: their admin-set boxes
    (own and groups'), or all three with the DEBUG grant - decided here, from the caller's own
    account, never from anything the client sends."""
    return visibility_of(actor)


CallerUsageVisibility = Annotated[UsageBoxes, Depends(_usage_visibility)]


@router.get("", response_model=list[ConversationSummary])
async def list_conversations(
    user_id: CallerId,
    limit: int = Query(20, ge=1, le=100),
    before: datetime | None = Query(None),
) -> list[ConversationSummary]:
    return await svc.list_conversations(user_id, limit=limit, before=before)


@router.get("/groups", response_model=list[ConversationGroup])
async def list_conversation_groups(
    user_id: CallerId,
    limit: int = Query(CONVERSATION_GROUP_DEFAULT_LIMIT, ge=1, le=CONVERSATION_GROUP_MAX_LIMIT),
) -> list[ConversationGroup]:
    """The sidebar's persona-partitioned conversation view: every
    non-empty group of the caller's conversations with its first page: every
    pinned row plus the *limit* newest unpinned ones (pins do not take slots).
    Declared before ``/{conversation_id}`` so ``groups`` is not parsed as an id."""
    return await groups_svc.list_conversation_groups(user_id, limit=limit)


@router.get("/prompt-history", response_model=PromptHistoryOut)
async def get_prompt_history(
    user_id: CallerId,
    persona_ids: Annotated[list[UUID], Query(min_length=1, max_length=PROMPT_HISTORY_MAX_PERSONAS)],
    q: str = Query("", max_length=PROMPT_HISTORY_MAX_QUERY_LENGTH),
    limit: int = Query(PROMPT_HISTORY_DEFAULT_LIMIT, ge=1, le=PROMPT_HISTORY_MAX_LIMIT),
) -> PromptHistoryOut:
    """The caller's own sent prompts that ran under any of the selected personas
    newest first, optionally filtered by a substring, identical
     texts collapsed to the newest, each with the skill the turn invoked. 422 for a
     persona the caller may not use. Declared before ``/{conversation_id}``."""
    try:
        return await prompt_history.list_prompt_history(user_id, persona_ids, query=q, limit=limit)
    except ValidationError as e:
        raise HTTPException(e.status_code, str(e)) from e


@router.get("/groups/{key}", response_model=ConversationGroupPage)
async def get_conversation_group_page(
    key: str,
    user_id: CallerId,
    cursor: str | None = Query(None),
    limit: int = Query(CONVERSATION_GROUP_PAGE_SIZE, ge=1, le=CONVERSATION_GROUP_MAX_LIMIT),
) -> ConversationGroupPage:
    """The next page of one group (``next_cursor`` from the previous page)."""
    try:
        return await groups_svc.get_conversation_group_page(
            user_id, key, cursor=cursor, limit=limit
        )
    except ValidationError as e:
        raise HTTPException(e.status_code, str(e)) from e


@router.delete("/groups/{key}", response_model=DeleteGroupResult)
async def delete_conversation_group(
    key: str,
    user_id: CallerId,
    expected_count: int | None = Query(None, ge=0),
) -> DeleteGroupResult:
    """Delete every conversation in the group except pinned ones and
    automation run logs. With ``expected_count`` (what the
    confirm showed), 409 and nothing deleted when the group now holds a
    different number to delete."""
    try:
        return await groups_svc.delete_conversation_group(
            user_id, key, expected_count=expected_count
        )
    except ValidationError as e:
        raise HTTPException(e.status_code, str(e)) from e
    except ConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e


@router.post(
    "/branch-from-run",
    response_model=BranchFromRunResult,
    status_code=status.HTTP_201_CREATED,
)
async def branch_from_run(
    body: BranchFromRunRequest,
    user_id: CallerId,
) -> BranchFromRunResult:
    """Copy one automation run's messages into a new, ordinary conversation.

    Ownership of the source conversation is enforced first — a caller who does
    not own ``source_conversation_id`` gets a 404, identical to every other
    route in this router. An unknown ``automation_run_id`` within a conversation
    you do own is also a 404.

    The new conversation is fully ordinary: no ``automation_id``, no
    ``automation_run_id`` on its messages, normal token-capped history, and normal
    (non-read-only) user RBAC.
    """
    try:
        conversation_id, title = await svc.branch_from_run(
            user_id,
            source_conversation_id=body.source_conversation_id,
            automation_run_id=body.automation_run_id,
        )
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
    return BranchFromRunResult(conversation_id=conversation_id, title=title)


@router.post(
    "/{conversation_id}/branch",
    response_model=BranchFromRunResult,
    status_code=status.HTTP_201_CREATED,
)
async def branch_from_answer(
    conversation_id: UUID,
    body: BranchFromAnswerRequest,
    user_id: CallerId,
) -> BranchFromRunResult:
    """Fork the conversation at an answer: a new conversation with every message
    up to and including ``message_id``, the same persona selection and a copy of
    the attachments; the original is untouched.

    404 for a conversation that is not the caller's and for a message that is not
    in it (indistinguishable). 409 with ``detail.code`` ``not_an_answer``,
    ``answer_failed`` or ``answer_not_finished`` for a message that cannot be
    branched.
    """
    try:
        new_id, title = await svc.branch_from_answer(
            user_id, conversation_id=conversation_id, message_id=body.message_id
        )
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
    except ConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, e.detail or str(e)) from e
    return BranchFromRunResult(conversation_id=new_id, title=title)


@router.get(
    "/{conversation_id}/messages/{message_id}/answer-check",
    response_model=AnswerCheckOut | None,
)
async def read_answer_check(
    conversation_id: UUID,
    message_id: UUID,
    actor: Actor = Depends(get_current_user_dual),
) -> AnswerCheckOut | None:
    """The answer's Answer check state (null when it offers none): read after a turn ends
    and while a check runs. 404 for a conversation or message that is not the caller's."""
    try:
        return await answer_checks.read_answer_check(
            actor.id, conversation_id, message_id, visibility_of(actor)
        )
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e


@router.post("/{conversation_id}/messages/{message_id}/answer-check", response_model=AnswerCheckOut)
async def check_answer(
    conversation_id: UUID,
    message_id: UUID,
    actor: Actor = Depends(get_current_user_dual),
) -> AnswerCheckOut:
    """Run the Answer check of one answer (a second model reviews it) and return its result.

    404 for a conversation that is not the caller's and for a message that is not in it
    (indistinguishable). 409 with ``detail.code`` ``check_not_available``, ``check_already_done``,
    ``check_running`` or ``check_no_model`` when no check may start; 502 when the reviewing
    model gave nothing usable (nothing is stored; the button is offered again)."""
    try:
        return await answer_checks.check_answer(
            actor, conversation_id, message_id, visibility_of(actor)
        )
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
    except ConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, e.detail or str(e)) from e
    except answer_checks.AnswerCheckFailedError as e:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, {"code": "check_failed", "message": str(e)}
        ) from e


@router.get("/{conversation_id}", response_model=ConversationDetail)
async def get_conversation(
    conversation_id: UUID,
    user_id: CallerId,
    visibility: CallerUsageVisibility = NO_USAGE,
) -> ConversationDetail:
    # A turn whose runner died (heartbeat past the
    # dead-after bound) is put back on the queue from its checkpoint here - or,
    # out of automatic continues, ended failed with Continue/Retry - so the read
    # never shows "Working…" forever.
    dead = await requeue_dead_turns(user_id=user_id, conversation_id=conversation_id)
    if dead:
        await announce_dead_turns(get_turn_runner(), dead)
    try:
        detail = await svc.get_conversation_detail(user_id, conversation_id, visibility)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
    # The turn this process is running (or has queued) for the
    # conversation (or another process, below), so a reload shows
    # "Waiting to start…" / "Working…".
    snapshot = get_turn_runner().snapshot(user_id, conversation_id)
    if snapshot.status != "idle":
        detail.active_turn = ActiveTurnOut(
            status=snapshot.status,
            wait_reason=snapshot.wait_reason,
            turn_id=snapshot.turn_id,
            user_message_id=snapshot.user_message_id,
            chain_step=snapshot.chain_step,
        )
        return detail
    # Nothing runs - but the turn may be PAUSED, which
    # only the database knows (it holds no task; it survives a restart).
    paused = await read_paused_turn(user_id, conversation_id)
    if paused is None:
        # Or it runs (or waits) on ANOTHER process, which
        # only the database knows; its frames reach this client over the bus.
        live = await read_live_turn(user_id, conversation_id)
        if live is not None:
            detail.active_turn = ActiveTurnOut(
                status="queued" if live.status == "queued" else "running",
                wait_reason=(await queued_wait_reason(user_id))
                if live.status == "queued"
                else None,  # type: ignore[arg-type]
                turn_id=live.turn_id,
                user_message_id=live.message_id,
                chain_step=live.chain_step,
            )
    if paused is not None:
        pause = paused.pause
        detail.active_turn = ActiveTurnOut(
            status="paused",
            wait_reason=paused.reason.value,
            turn_id=pause.turn_id if pause is not None else None,
            user_message_id=paused.message_id,
            chain_step=paused.chain_step,
            question=(
                ActiveTurnQuestionOut(
                    request_id=paused.claim.hex,
                    calls_made=pause.calls_made,
                    soft_limit=pause.soft_limit,
                    hard_limit=pause.hard_limit,
                )
                if pause is not None and paused.reason == TurnWaitReason.TOOL_LIMIT
                else None
            ),
            choice=(
                ActiveTurnChoiceOut(
                    request_id=paused.claim.hex,
                    question=pause.choice.question,
                    options=[UserChoiceOptionOut(**o) for o in pause.choice.options],
                    multiple=pause.choice.multiple,
                    allow_other=pause.choice.allow_other,
                    secret=(
                        UserChoiceSecretOut(**choice_secret_out(pause.choice))
                        if pause.choice.secret is not None
                        else None
                    ),
                )
                if pause is not None
                and pause.choice is not None
                and paused.reason == TurnWaitReason.USER_CHOICE
                else None
            ),
            confirm=active_confirm(paused),
        )
    return detail


@router.get("/{conversation_id}/usage", response_model=ConversationUsageOut)
async def get_conversation_usage(
    conversation_id: UUID,
    user_id: CallerId,
    visibility: CallerUsageVisibility = NO_USAGE,
) -> ConversationUsageOut:
    """The conversation's total tokens and estimated cost, with a breakdown by
    model - the "Usage" entry of its menu. Owner-scoped (404 for
    anyone else's), and 403 for a user who may be shown no usage; a user who
    has no Cost box gets no cost field, one without Tokens no token fields;
    Model alone shows nothing here."""
    if not (visibility.tokens or visibility.cost):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Usage is not shown for your account")
    try:
        return await svc.get_conversation_usage(user_id, conversation_id, visibility)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e


@router.post("/{conversation_id}/seen", status_code=status.HTTP_204_NO_CONTENT)
async def mark_seen(conversation_id: UUID, user_id: CallerId) -> None:
    """The caller has seen the conversation's latest reply: sets the seen marker and clears the
    sidebar dot on all their devices.
    The same as the ``conversation_seen`` socket frame, for a client whose
    socket is down. 404 for someone else's conversation."""
    if not await mark_conversation_seen(user_id, conversation_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
    get_turn_runner().publish_user(user_id, seen_frame(conversation_id))


@router.get("/{conversation_id}/summary", response_model=ConversationSummaryTextOut)
async def get_conversation_summary(
    conversation_id: UUID, user_id: CallerId
) -> ConversationSummaryTextOut:
    """The conversation's rolling summary text, for the thread's "Show summary".
    404 for someone else's conversation and for one with no
     summary."""
    try:
        return await svc.get_conversation_summary(user_id, conversation_id)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e


@router.get(
    "/{conversation_id}/messages/{message_id}/secrets/{secret_id}",
    response_model=SecretValueOut,
)
async def reveal_message_secret(
    conversation_id: UUID,
    message_id: UUID,
    secret_id: UUID,
    user_id: CallerId,
    response: Response,
) -> SecretValueOut:
    """The value of one secret of the reveal box under an answer. Owner
    only: someone else's message, an unknown id, a dismissed or expired secret are all the
    same 404."""
    response.headers["Cache-Control"] = "no-store"  # a secret value: never cached
    try:
        return await message_secrets.reveal(user_id, conversation_id, message_id, secret_id)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e


@router.delete(
    "/{conversation_id}/messages/{message_id}/secrets/{secret_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def dismiss_message_secret(
    conversation_id: UUID, message_id: UUID, secret_id: UUID, user_id: CallerId
) -> None:
    """Drop one secret of the reveal box for good; idempotent for the
    owner. A rotated secret is a Rotate on the Automations screen."""
    try:
        await message_secrets.dismiss(user_id, conversation_id, message_id, secret_id)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e


@router.patch(
    "/{conversation_id}/messages/{message_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def patch_message(
    conversation_id: UUID, message_id: UUID, body: MessagePatchIn, user_id: CallerId
) -> None:
    """The employee's x on the "Save as a skill" / "Automate this" chip: clear
    the answer's stored suggestion for good. Owner only: someone else's message, a wrong
    conversation and an unknown id are the same 404; idempotent for the owner."""
    try:
        await save_as_suggestion.dismiss(user_id, conversation_id, message_id)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e


@router.put("/{conversation_id}/draft", response_model=ConversationDraftOut)
async def save_conversation_draft(
    conversation_id: UUID,
    body: ConversationDraftIn,
    user_id: CallerId,
) -> ConversationDraftOut:
    """Save the composer text as this conversation's draft, replacing any
    earlier one (part 2). 404 for someone else's conversation, 422
    for blank or over-long text."""
    if len(body.text) > MAX_CONVERSATION_DRAFT_LENGTH:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "That draft is too long to save "
            f"({MAX_CONVERSATION_DRAFT_LENGTH:,} characters at most).",
        )
    try:
        return await svc.save_draft(user_id, conversation_id, body.text)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e


@router.delete("/{conversation_id}/draft", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation_draft(conversation_id: UUID, user_id: CallerId) -> None:
    """Discard the conversation's draft; idempotent (part 2)."""
    try:
        await svc.delete_draft(user_id, conversation_id)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e


@router.patch("/{conversation_id}", response_model=ConversationSummary)
async def patch_conversation(
    conversation_id: UUID,
    body: ConversationPatch,
    user_id: CallerId,
) -> ConversationSummary:
    try:
        return await svc.update_conversation(
            user_id, conversation_id, pinned=body.pinned, title=body.title
        )
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e


@router.put("/{conversation_id}/personas", response_model=ConversationPersonasResult)
async def repick_conversation_personas(
    conversation_id: UUID,
    body: ConversationPersonasUpdate,
    user_id: CallerId,
) -> ConversationPersonasResult:
    """Pick a new persona selection for a conversation that has none the
    caller can still reach: 404 for someone else's
    conversation, 409 (``selection_fixed``) while a selected persona is
    still usable, 422 for a persona outside the caller's connected, enabled
    set. Old turns keep their persona/skill trace."""
    try:
        return await svc.repick_conversation_personas(user_id, conversation_id, body.persona_ids)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
    except ConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    except ValidationError as e:
        raise HTTPException(e.status_code, str(e)) from e


@router.delete("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(
    conversation_id: UUID,
    user_id: CallerId,
) -> None:
    try:
        await svc.delete_conversation(user_id, conversation_id)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e


@router.delete("", response_model=DeleteAllResult)
async def delete_all_conversations(user_id: CallerId) -> DeleteAllResult:
    return DeleteAllResult(deleted_count=await svc.delete_all_conversations(user_id))


def _served_media_type(stored: str) -> str:
    """The type a download is served under: the stored type, lower-cased with
    parameters and blanks dropped, when it is on the allowlist
    (``ATTACHMENT_DOWNLOAD_SAFE_MEDIA_TYPES``); anything else — HTML, SVG, XML,
    scripts, unknown or malformed types, any spelling of them — is opaque."""
    base = stored.split(";", 1)[0].strip().lower()
    return base if base in ATTACHMENT_DOWNLOAD_SAFE_MEDIA_TYPES else "application/octet-stream"


_DOWNLOAD_CHUNK_BYTES = 256 * 1024
_ASCII_UNSAFE = re.compile(r"[^A-Za-z0-9._ -]")


def _content_disposition(inline: bool, filename: str | None) -> str:
    name = sanitize_filename(filename, fallback="attachment")
    ascii_name = _ASCII_UNSAFE.sub("_", name)
    kind = "inline" if inline else "attachment"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


def _chunks(data: bytes) -> Iterator[bytes]:
    for start in range(0, len(data), _DOWNLOAD_CHUNK_BYTES):
        yield data[start : start + _DOWNLOAD_CHUNK_BYTES]


@router.get("/{conversation_id}/attachments/{attachment_id}")
async def download_attachment(
    conversation_id: UUID,
    attachment_id: UUID,
    user_id: CallerId,
) -> StreamingResponse:
    """Stream one attachment's decrypted bytes: an
    upload of the caller's own, or a file an execution environment delivered
    with a reply. Owner only; a conversation or attachment that is not the
    caller's is a 404, like every route here.

    A raster image whose BYTES really are that image (png, jpeg, webp, gif)
    is served ``inline``; everything else — SVG, HTML and every other active
    or unknown format included — as ``Content-Disposition: attachment``.
    Every response carries ``X-Content-Type-Options: nosniff`` and
    ``Content-Security-Policy: sandbox; default-src 'none'``, so even a
    download opened in a tab can run nothing."""
    try:
        download = await svc.read_attachment_for_download(user_id, conversation_id, attachment_id)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
    media_type = _served_media_type(download.media_type)
    inline = is_inline_safe(media_type) and sniff_media_type(download.data) == media_type
    return StreamingResponse(
        _chunks(download.data),
        media_type=media_type,
        headers={
            "Content-Disposition": _content_disposition(inline, download.filename),
            "Content-Length": str(len(download.data)),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": ATTACHMENT_DOWNLOAD_CSP,
            "Cache-Control": "private, no-store",
        },
    )


def _upload_limit(media_type: str) -> int:
    """The most bytes one upload of *media_type* may have: today's image and
    document limits, and for any other type (a file for an execution
    environment) ``ENVIRONMENT_ATTACHMENT_MAX_BYTES``."""
    if media_type in ALLOWED_IMAGE_MEDIA_TYPES:
        return MAX_IMAGE_BYTES
    if media_type in ALLOWED_DOCUMENT_MEDIA_TYPES:
        return MAX_DOCUMENT_BYTES
    return ENVIRONMENT_ATTACHMENT_MAX_BYTES


async def _receive_upload(
    request: Request, user_id: UUID, conversation_id: UUID | None, persona_ids: str | None
) -> UploadedAttachment:
    try:
        async with uploads.upload_slot(user_id):
            await uploads.ensure_pending_room(user_id)  # early, before the body is read
            return await _read_and_store_upload(request, user_id, conversation_id, persona_ids)
    except uploads.TooManyUploadsInFlightError as e:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(e)) from e
    except ConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e


async def _read_and_store_upload(
    request: Request, user_id: UUID, conversation_id: UUID | None, persona_ids: str | None
) -> UploadedAttachment:
    try:
        media_type = uploads.normalise_media_type(request.headers.get("content-type"))
    except ValidationError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e
    raw_name = request.headers.get(UPLOAD_FILENAME_HEADER)
    filename = (
        sanitize_filename(unquote(raw_name, errors="replace"), fallback="attachment")
        if raw_name
        else None
    )
    limit = _upload_limit(media_type)
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE, f"The file is larger than {limit} bytes."
        )
    if is_sandbox_only_media_type(media_type):
        ids: list[UUID] = []
        try:
            ids = [UUID(p) for p in (persona_ids or "").split(",") if p.strip()]
        except ValueError as e:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid persona_ids") from e
        if not await conversation_files_allowed(
            user_id, conversation_id=conversation_id, persona_ids=ids
        ):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "This file type can be attached only to a conversation with a persona that "
                "has an execution environment or a service.",
            )
    # Read under a byte counter and stop one byte over the cap: the body is
    # never held beyond limit + one chunk. (The blob store takes the whole
    # ciphertext in one call, so the file is buffered up to its cap, no more.)
    buffer = bytearray()
    async for chunk in request.stream():
        buffer += chunk
        if len(buffer) > limit:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE, f"The file is larger than {limit} bytes."
            )
    if not buffer:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The file is empty.")
    try:
        stored = await uploads.store_pending_upload(
            user_id=user_id,
            conversation_id=conversation_id,
            media_type=media_type,
            filename=filename,
            data=bytes(buffer),
        )
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
    except ConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    return UploadedAttachment(
        attachment_id=stored.attachment_id,
        filename=stored.filename,
        media_type=stored.media_type,
        byte_size=stored.byte_size,
    )


@router.post("/attachments", response_model=UploadedAttachment, status_code=status.HTTP_201_CREATED)
async def upload_attachment_before_conversation(
    request: Request,
    user_id: CallerId,
    persona_ids: str | None = Query(
        None, description="Comma-separated persona ids the first turn will select"
    ),
) -> UploadedAttachment:
    """Upload one file for a conversation that does not exist yet (the first
    turn). Like the per-conversation route below, but the sandbox-only gate
    reads *persona_ids*, the personas the first frame will select."""
    return await _receive_upload(request, user_id, None, persona_ids)


@router.delete("/attachments/{attachment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_pending_attachment(attachment_id: UUID, user_id: CallerId) -> None:
    """Delete one of the caller's own PENDING uploads (a composer chip was
    removed before the message was sent), freeing its place under the
    per-user pending cap. 204 on success. 404 for anything else — another
    user's upload, one already bound to a message, an unknown id — without
    saying which."""
    try:
        await uploads.delete_pending_upload(user_id, attachment_id)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found") from e


@router.post(
    "/{conversation_id}/attachments",
    response_model=UploadedAttachment,
    status_code=status.HTTP_201_CREATED,
)
async def upload_attachment(
    conversation_id: UUID, request: Request, user_id: CallerId
) -> UploadedAttachment:
    """Upload ONE file: the raw request body, its media type
    in ``Content-Type`` and its name percent-encoded in ``X-CollHive-Filename``.
    Stored as a pending upload owned by the caller; a chat frame's
    ``attachment_ids`` binds it to a message (an unsent upload is deleted
    after 24 hours). The body is read under a byte counter: an image over
    10 MB, a document over 25 MB or any other file over 32 MiB is refused 413
    without being read to the end. A file no model reads is accepted only
    when a persona of the conversation has an execution environment the user
    can use (400 otherwise). Owner only (404)."""
    return await _receive_upload(request, user_id, conversation_id, None)
