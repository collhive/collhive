"""Employee chat WebSocket endpoint.

Protocol:
  Client → Server (first message):
    {"message": "<text>", "detailed_view": true|false}

  Server → Client (zero or more, only when detailed view is active):
    {"type": "trace_event", "event_type": "<str>", "sequence": <int>,
     "actor": "<str>", "payload": {…}}

  Server → Client (final, on success):
    {"type": "response", "content": "<text>"}

  Server → Client (on error):
    {"type": "error", "code": "<str>", "detail": "<str>", "retryable": <bool>,
     "wrote_tools": [<str>, …], "user_message_id": "<uuid>"|null}

  Client → Server (a retry): the same frame with
    "retry_of": "<user_message_id>" — the stored prompt is re-run, nothing
    new is stored (see ChatIncomingMessage.retry_of).

  Client → Server (a Continue of a failed turn): the same frame
    with "resume_of": "<user_message_id>" — the stored prompt, continued from
    the tool calls its failed attempt already made (none is run again; see
    ChatIncomingMessage.resume_of).

Auth (two paths):
  Bearer   — token sent as the first frame `{"type":"auth","token":...}` (the parked
             native apps; the deprecated `?token=` query form still works).
  Web      — Session cookie (`collhive_web_session`, see
             backend/auth/session.py) + `?csrf=<token>` query parameter.
             Browsers send the cookie automatically; the CSRF token prevents CSRF attacks.

Connection lifetime:
  One WebSocket connection carries many turns. The backend runs a `while True` message
  loop and only closes the socket on disconnect, auth failure, or unrecoverable error.
  Auth is re-validated at the start of every turn; each turn gets a fresh AsyncSession.
"""

import asyncio
import base64
import contextlib
import logging
import re
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic_ai.exceptions import ContentFilterError, ModelHTTPError
from pydantic_ai.messages import BinaryContent

from backend.agents.chain import ChainRun
from backend.agents.exceptions import ProfileDeniedError, RBACDeniedError, TurnPausedError
from backend.agents.groups.base import (
    NoSkillsConfiguredError,
    PersonaSubagent,
    TurnWrites,
    UndeclaredToolError,
    resume_state_of,
    turn_dispatched_writes,
)
from backend.agents.llm import (
    AnswerRegenerationFailedError,
    CutOff,
    FallbackCannotReadAttachmentsError,
    LLMTransientError,
    TurnModels,
    _aggregate_usage,
    _stream_reset_cb,
    _text_chunk_cb,
    debug_mode_ctx,
    turn_models,
)
from backend.agents.resume import (
    PAUSED_ANSWERS,
    PauseInfo,
    ResumeState,
    TurnGathered,
    choice_card,
    turn_gathered,
)
from backend.agents.resume import storable as resume_storable
from backend.agents.supervisor import (
    AttachmentsUnreadableError,
    PersonaSelectionRequiredError,
    RouteSelectionError,
    SkillNotInvocableError,
    Supervisor,
    SupervisorResult,
)
from backend.agents.tool_results import extract_tool_result_images
from backend.api import relay_bus
from backend.api.chat_pauses import (
    answer_paused_question,
    answer_tool_confirm_question,
    answer_user_choice_question,
    choice_frame,
    client_turn_frame,
    confirm_frame,
    live_turn_snapshot,
    paused_frames,
    paused_turn_of,
    question_frame,
    resume_desktop_paused_turns,
    resume_if_desktop_arrived,
    stop_dead_turn,
    stop_paused_turn,
    stop_paused_turn_for_new_prompt,
    stop_queued_turn,
)
from backend.api.relay_registry import RelayConnection, relay_registry
from backend.api.schemas.chat import error_retryable
from backend.api.ws_router import (
    PRESENCE_FRAME_TYPE,
    SEEN_FRAME_TYPE,
    STOP_FRAME_TYPE,
    UNWATCH_FRAME_TYPE,
    WATCH_FRAME_TYPE,
    FrameRouter,
    PendingReplyRegistry,
    read_auth_frame,
)
from backend.api_wrappers.runtime import WrapperDispatchError
from backend.auth.dev import get_or_create_dev_admin
from backend.auth.jwt import (
    _warn_if_dev_token_with_bypass_disabled,
    resolve_idp_user,
)
from backend.auth.session import _COOKIE_NAME, load_and_renew_session, parse_session_token
from backend.constants import (
    ALLOWED_IMAGE_MEDIA_TYPES,
    ANSWER_INTERRUPTED_DETAIL,
    CALL_DESKTOP_LOST_RESULT,
    CALL_LOST_RESULT,
    CALL_STOPPED_RESULT,
    CHAT_CHAIN_MAX_SECONDS,
    CLIENT_TURN_ID_MAX_LEN,
    CONTENT_FILTERED_DETAIL,
    CONTEXT_TOO_LONG_DETAIL,
    CONTINUE_NOT_ALLOWED_DETAIL,
    DEFAULT_DEV_AUTH_BYPASS,
    ENV_DEV_AUTH_BYPASS,
    ENVIRONMENT_EARLIER_ATTACHMENTS_LISTED,
    FAILURE_KIND_OUTPUT_LIMIT,
    FAILURE_KIND_OUTPUT_RETRIES,
    FALLBACK_NO_ATTACHMENT_SUPPORT_DETAIL,
    INLINE_ATTACHMENTS_RETIRED_DETAIL,
    LOCAL_DISPATCH_TIMEOUT_SECONDS,
    MAX_CONVERSATION_PERSONAS,
    MAX_IMAGE_BYTES,
    MAX_IMAGES_PER_MESSAGE,
    MODEL_OUTPUT_LIMIT_DETAIL,
    MODEL_OUTPUT_RETRIES_DETAIL,
    MODEL_REFUSED_DETAIL,
    PAUSE_UNAVAILABLE_DETAIL,
    PERSONA_REQUIRED_DROPPED_OUT_DETAIL,
    PERSONA_REQUIRED_MONITORING_DETAIL,
    PERSONA_REQUIRED_NEVER_SELECTED_DETAIL,
    PERSONA_SELECTION_UNAVAILABLE_DETAIL,
    PROFILE_DENIED_DETAIL,
    RESUME_NOT_ALLOWED_DETAIL,
    RETRY_NOT_ALLOWED_DETAIL,
    SKILL_NOT_INVOCABLE_DETAIL,
    TURN_ERROR_TRACE_SEQUENCE,
    TURN_IN_PROGRESS_DETAIL,
    TURN_PAUSED_TRACE_SEQUENCE,
    TURN_STOPPED_DETAIL,
    TURN_STOPPED_TRACE_SEQUENCE,
    dev_auth_token,
    env_bool,
    llm_transient_detail,
)
from backend.conversations.attachments import (
    AttachmentRef,
    AttachmentValidationError,
    is_sandbox_only_media_type,
    modality_for_media_type,
)
from backend.db.constants import (
    AuditStatus,
    ConversationActivity,
    CutOffReason,
    DetailedViewMode,
    Modality,
    TraceActor,
    TraceEventType,
    TurnStatus,
    TurnWaitReason,
)
from backend.environments.context import (
    OutputCollector,
    SessionOwner,
    environment_status_cb,
    turn_daemons_restarted,
    turn_output_collector,
    turn_session_owner,
    turn_stop_requested,
)
from backend.identity.tokens import OAuthTransientError
from backend.mcp_client.client import McpCallError
from backend.oauth.consent import OAuthConsentRequired, begin_consent, get_server_for_consent
from backend.providers.refusal import RefusalCategory, classify_model_refusal, log_model_refusal
from backend.services import _supervisor, message_secrets, push_notifications
from backend.services._conversations_persistence import (
    ContinueNotAllowed,
    ConversationTurnInProgressError,
    PausedTargetMismatch,
    RetryNotAllowed,
    answer_routing_payload,
    append_to_assistant_message,
    claim_answer_prompt,
    clear_pending_clarification,
    clear_resume_state,
    create_conversation,
    delete_conversation_draft,
    discard_user_message,
    load_active_user,
    load_continue_files,
    load_continue_target,
    load_conversation_owned_by,
    load_history_for_llm,
    load_paused_resume_target,
    load_queued_target,
    load_resume_target,
    load_retry_target,
    persist_assistant_message,
    persist_message_attachments,
    persist_user_message,
    set_pending_clarification,
)
from backend.services._conversations_personas import (
    is_monitoring_conversation,
    persist_conversation_personas,
    resolve_validated_persona_selection,
    selection_state,
)
from backend.services._conversations_title_generator import generate_title
from backend.services._session import session
from backend.services.active_turns import read_live_turn
from backend.services.actor import Actor
from backend.services.attachment_uploads import (
    PendingUpload,
    bind_pending_uploads,
    sandbox_only_in,
    validate_pending_uploads,
)
from backend.services.chain_steps import (
    ChainState,
    live_persona_count,
    load_chain_state,
    prompt_step_marker,
    user_is_active,
)
from backend.services.chat_turn import (
    conversation_files_allowed,
    get_answering_modalities,
    get_chat_max_personas_per_turn,
    get_detailed_view_mode,
    get_user_running_turns_limit,
)
from backend.services.conversation_activity import mark_conversation_seen
from backend.services.debug_gate import debug_payloads_allowed
from backend.services.environment_files import (
    AttachmentMeta,
    adopt_pending_delivered_files,
    delete_pending_delivered_files,
    earlier_attachment_metas,
    load_pending_delivered_files,
    message_attachment_ids,
    persist_delivered_files,
    read_conversation_attachment,
    store_pending_delivered_files,
)
from backend.services.errors import ValidationError
from backend.services.failed_turn_audit import FailedTurnAudit, error_phase_of, failed_turn_audit
from backend.services.mcp_credentials import CredentialRefused, CredentialRequired
from backend.services.paused_turns import is_still_paused
from backend.services.turn_heartbeat import (
    claim_superseded,
    end_turn_attempt,
    hand_back_attempt,
    holds_claim,
    mark_chain_step,
    pause_turn_attempt,
    set_turn_frame_id,
    set_turn_status,
    start_turn_heartbeat,
    stop_turn_heartbeat,
    write_turn_checkpoint,
)
from backend.services.turn_queue import ClaimedTurn, enqueue_attempt, queued_wait_reason
from backend.services.usage_cost import UsageCost, snapshot_of
from backend.services.usage_totals import answer_usages
from backend.services.usage_view import merge_usage, usage_from_snapshot, visibility_of
from backend.telemetry.logging import request_id_ctx
from backend.telemetry.progress import ProgressKind, _progress_cb
from backend.telemetry.writer import (
    _local_dispatch_cb,
    _trace_stream_cb,
    write_audit_event,
    write_trace_event,
)
from backend.turns import (
    FrameSubscriber,
    TurnAddress,
    TurnContext,
    TurnRunner,
    get_turn_runner,
)
from backend.turns.frames import added_frame, seen_frame
from backend.turns.queue_events import announce_dead_turns, announce_queued

if TYPE_CHECKING:
    # Annotation-only: never imported at runtime (scripts/check-db-access.py
    # skips `if TYPE_CHECKING:` blocks — the rule governs RUNTIME
    # ownership of database access). The turn loop legitimately traffics in
    # an ORM User inside its own held session — see _auth's docstring.
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.identity import User

logger = logging.getLogger(__name__)

_CLIENT_TURN_ID_RE = re.compile(rf"[A-Za-z0-9_-]{{1,{CLIENT_TURN_ID_MAX_LEN}}}")

router = APIRouter(tags=["chat"])


@router.websocket("/ws/chat")
async def chat_websocket(
    websocket: WebSocket,
    token: str | None = None,
    csrf: str | None = None,
) -> None:
    # `token` (the query form) is DEPRECATED: a URL is logged. A bearer client sends the token in
    # the first frame (`{"type":"auth","token":...}`); the query form stays only for the parked
    # native apps and stale clients, and is removed in the release ARCHITECTURE.md names. The web
    # app's cookie + `csrf` form is unchanged.
    await _handle_chat(websocket, token, csrf)


class _SocketSubscriber:
    """A WebSocket as a ``FrameSubscriber`` of the turn runner:
    the runner hands it frames, the socket sends them. A send on a closed
    socket raises, and the runner then drops this subscriber."""

    def __init__(self, websocket: WebSocket) -> None:
        self._websocket = websocket

    async def send(self, frame: dict) -> None:
        await self._websocket.send_json(frame)

    async def close(self, code: int) -> None:
        """The runner dropped this socket for being too slow: closing it makes
        the client reconnect and re-read, instead of a stream that stopped."""
        await self._websocket.close(code=code)


class _NullTurnContext:
    """The ``TurnContext`` of a turn run outside the runner (a direct
    ``_process_turn`` call): frames go straight to *sink*, there is no queue
    and no Stop."""

    def __init__(self, sink: Any, pending_replies: PendingReplyRegistry | None) -> None:
        self.sink = sink
        # A direct call can pause only when the caller passed a reply registry
        # (the old "somebody can be asked" signal): nobody to ask, no pause.
        self.can_pause = pending_replies is not None
        self.paused_reason: str | None = None
        self.stop_requested = False
        self.stop_pending = False
        self.hands_back = False
        self.runner_id = None

    async def send(self, frame: dict) -> None:
        await self.sink.send_json(frame)

    def bind_conversation(self, conversation_id: UUID) -> None:
        pass

    def bind_prompt(self, user_message_id: UUID, claim: UUID, turn_id: str) -> None:
        pass

    async def acquire_slot(self, user_limit: int) -> None:
        pass

    def pause(self, reason: str, announce: bool = True) -> None:
        if announce:
            self.paused_reason = reason

    def set_outcome(self, activity: Any) -> None:
        pass

    def begin_step(self) -> None:
        pass

    def note_chain_step(self, step: int) -> None:
        pass

    def begin_finishing(self) -> None:
        pass


@dataclass(frozen=True)
class _ChainContinue:
    """A chained turn's step ended with another persona still to be asked: the prompt and the
    claim the next step keeps (the attempt is NOT ended between steps)."""

    conversation_id: UUID
    message_id: UUID
    claim: UUID


def _step_persona(chain: ChainRun | None) -> UUID | None:
    """The persona the Supervisor picked for the step (a reply the step stores on failing)."""
    return chain.picked_persona_id if chain is not None else None


class _ChainEnded(Exception):
    """The router decided no other persona is needed: the step has no answer to store."""


@dataclass(frozen=True)
class TurnIntake:
    """Where a frame is received: the process's runner (for
    the sender's watch and the announcements) and the socket that sent it, if
    any (a desktop connecting resumes turns no socket sent)."""

    runner: TurnRunner
    origin: FrameSubscriber | None = None
    # Has a Stop for this conversation arrived since the frame did?
    # Each intake is a task of its own, so a Stop pressed right after Send can reach
    # the server before the attempt is queued and find nothing to stop.
    stop_requested: Callable[[UUID], bool] | None = None


async def _hand_back_and_announce(
    user_id: UUID, conversation_id: UUID | None, message_id: UUID, claim: UUID
) -> None:
    """A runner shutting down returns the attempt to the queue (uncounted) and tells
    the watchers it waits again ("Waiting to start…"), so none keeps showing the
    partial state of the run that was cut off."""
    if await hand_back_attempt(message_id, claim) and conversation_id is not None:
        with contextlib.suppress(Exception):
            await announce_queued(get_turn_runner(), user_id, conversation_id, message_id)


async def _queue_attempt(
    intake: TurnIntake,
    actor: Actor,
    conversation_id: UUID,
    message_id: UUID,
    claim: UUID,
    request: dict[str, Any],
) -> bool:
    """Put the claimed, stored attempt on the runner queue and tell the clients
    it waits: the sender follows the conversation first (its frames now come over
    the bus, from whichever runner takes the turn), then the request is stored
    and the runners woken. False when the attempt could no longer be queued (it
    was ended under us)."""
    if intake.origin is not None:
        await intake.runner.watch(actor.id, conversation_id, intake.origin)
    if not await enqueue_attempt(message_id, claim, request):
        return False
    if intake.stop_requested is not None and intake.stop_requested(conversation_id):
        # A Stop arrived while this was being stored: the turn ends as stopped
        # without ever running (a runner that claimed it in between is stopped
        # over the bus).
        frames = await stop_queued_turn(intake.runner, actor, conversation_id)
        if frames is None:
            await intake.runner.stop(TurnAddress(conversation_id), requested_by=actor.id)
        return True
    await announce_queued(
        intake.runner, actor.id, conversation_id, message_id, request.get("client_turn_id")
    )
    return True


class _AuditAlreadyWritten(Exception):
    """Control flow: the turn's audit row was scheduled before its pause was
    stored."""


def _log_intake_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("Queueing a chat turn failed", exc_info=task.exception())


def _log_task_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("Resuming paused turns failed", exc_info=task.exception())


# A push device id: the SHA-256 of its endpoint, hex (see ``push_notifications.hash_endpoint``).
_DEVICE_HASH = re.compile(r"^[0-9a-f]{64}$")


def _uuid_or_none(value: object) -> UUID | None:
    try:
        return UUID(str(value)) if value else None
    except (ValueError, AttributeError, TypeError):
        return None


async def _handle_chat(
    websocket: WebSocket,
    token: str | None,
    csrf: str | None,
) -> None:
    await websocket.accept()
    logger.debug("WS accepted: token=%s csrf=%s", bool(token), bool(csrf))

    # --- initial auth (one-shot; establishes the user identity for logging) -------
    # Sessions come from the service seam: backend.db.session is a
    # banned import here, and the turn loop legitimately still holds one
    # session per turn (Supervisor.run / conversations.persistence /
    # oauth.consent all take a db until they are moved out of this module).
    try:
        if not token and not (csrf and websocket.cookies.get(_COOKIE_NAME)):
            token = await read_auth_frame(websocket)
        async with session() as auth_db:
            # The connection keeps the frozen Actor, never the ORM
            # row. A turn's session rolls back on its error path, which expires
            # every instance it holds; once that session closes, the row is
            # detached AND expired, and any later `user.id` / `user.email` (the
            # teardown's relay deregistration and log lines below) raised
            # DetachedInstanceError.
            actor = await Actor.for_user(auth_db, await _auth(token, csrf, websocket, auth_db))
    except Exception:
        logger.warning("WS auth failed", exc_info=True)
        await _safe_close(websocket, code=4001, reason="Unauthorized")
        return
    logger.debug("WS authenticated: user=%s", actor.email)

    # --- persistent message loop — one connection, many turns --------------------
    # The FrameRouter owns the receive_json() loop and classifies inbound frames
    # by type. A chat-turn frame is handed to the TURN RUNNER: the
    # turn is a task of the process, not of this connection, so closing the
    # socket never cancels it - the answer is always saved, and this user can
    # watch it again from any socket. This socket is only a subscriber.
    runner = get_turn_runner()
    subscriber = _SocketSubscriber(websocket)
    intake_tasks: set[asyncio.Task] = set()
    # The state frames a watch sends: cancelled with the socket.
    watch_tasks: set[asyncio.Task] = set()
    # Conversations with a frame being stored, and those a Stop reached meanwhile.
    intake_convs: dict[UUID, int] = {}
    pending_stops: set[UUID] = set()

    async def _stub_handler(_data: dict) -> None:  # pragma: no cover
        pass

    async def _start_turn(data: dict) -> None:
        # `actor` is read when the frame arrives (a re-auth may refresh it).
        # `resume_paused` / `paused_turn_id` are the server's own (built by
        # `chat_pauses` and never through here): a client frame carrying them
        # is stripped.
        data = client_turn_frame(data)
        # A new prompt in a conversation
        # whose turn is paused counts as Stop - the paused turn ends first.
        # The sender's client stops its own paused turn locally; the others
        # watching the conversation are told (frames never go to the sender,
        # whose next turn they would otherwise land on).
        await stop_paused_turn_for_new_prompt(runner, actor, data, exclude=subscriber)
        # No process runs the turn because it received the
        # prompt. The frame's front half (validation, the conversation, the
        # stored prompt and its files) runs here, as a task of its own so the
        # socket's frame loop (Stop, watch) stays responsive; the attempt is then
        # queued and a chat runner takes it.
        conv_key = _uuid_or_none(data.get("conversation_id"))
        task = asyncio.create_task(_intake_turn(data))
        intake_tasks.add(task)
        if conv_key is not None:
            intake_convs[conv_key] = intake_convs.get(conv_key, 0) + 1

            def _intake_done(_t: asyncio.Task, key: UUID = conv_key) -> None:
                intake_convs[key] = intake_convs.get(key, 1) - 1
                if intake_convs[key] <= 0:
                    intake_convs.pop(key, None)
                    pending_stops.discard(key)

            task.add_done_callback(_intake_done)
        task.add_done_callback(intake_tasks.discard)
        task.add_done_callback(_log_intake_failure)

    frame_router = FrameRouter(websocket, _stub_handler, start_turn=_start_turn)
    # Every chat socket of the user is on their channel
    # (sidebar dots, the seen marker, sidebar changes), whichever conversation
    # it shows.
    await runner.subscribe_user(actor.id, subscriber)
    relay_bus.install(runner, _forward_local_dispatch)

    async def _intake_turn(data: dict) -> None:
        # `actor` is intentionally a nonlocal - re-auth may refresh the binding.
        nonlocal actor
        intake = TurnIntake(
            runner=runner, origin=subscriber, stop_requested=pending_stops.__contains__
        )
        refreshed = await _intake_one_turn(websocket, token, csrf, data, intake, actor.email)
        if refreshed is not None:
            actor = refreshed

    async def _state_frames(conversation_id: UUID) -> list[dict]:
        """What this process knows, from the runner and the database, of the
        conversation's turn: the live snapshot of a turn running here; else a
        paused turn (it holds no task: its reason and the stored question); else
        a turn queued or running on ANOTHER process (the database's word)."""
        snapshot = runner.snapshot(actor.id, conversation_id)
        if snapshot.status != "idle":
            return [snapshot.frame()]
        paused = await paused_turn_of(actor.id, conversation_id)
        if paused is not None:
            return paused_frames(paused)
        live = await read_live_turn(actor.id, conversation_id)
        if live is not None:
            wait = await queued_wait_reason(actor.id) if live.status == "queued" else None
            # A turn another process RUNS has text written so far,
            # which only that process knows - ask it (once). A queued turn has none.
            text = ""
            progress = None
            if live.status != "queued":
                asked = await runner.ask_state(
                    actor.id, conversation_id, live.turn_id, live.runner_id
                )
                if asked is not None:
                    text, progress = asked
            return [live_turn_snapshot(live, wait, text, progress).frame()]  # type: ignore[arg-type]
        return [snapshot.frame()]

    async def _on_watch(data: dict) -> None:
        conversation_id = _uuid_or_none(data.get("conversation_id"))
        if conversation_id is None:
            return
        async with session() as db:
            owned = await load_conversation_owned_by(db, conversation_id, actor.id)
        if owned is None:
            return
        # Follows the conversation's channel first (the subscription is in effect
        # when this returns), so no frame falls between the state read below and
        # the frames that follow it.
        await runner.watch(actor.id, conversation_id, subscriber)
        # The state may need an answer from another process (up to
        # BUS_CONTROL_ACK_TIMEOUT_SECONDS): sent from a task of its own, so the
        # socket's frame loop (Stop, `local_dispatch_result`) is never stalled.
        _spawn_state_frames(conversation_id)

    def _spawn_state_frames(conversation_id: UUID) -> None:
        task = asyncio.create_task(_send_state_frames(conversation_id))
        watch_tasks.add(task)
        task.add_done_callback(watch_tasks.discard)
        task.add_done_callback(_log_task_failure)

    async def _send_state_frames(conversation_id: UUID) -> None:
        for frame in await _state_frames(conversation_id):
            await _safe_send(websocket, frame)

    async def _on_unwatch(data: dict) -> None:
        conversation_id = _uuid_or_none(data.get("conversation_id"))
        if conversation_id is not None:
            runner.unwatch(actor.id, conversation_id, subscriber)

    async def _on_stop(data: dict) -> None:
        conversation_id = _uuid_or_none(data.get("conversation_id"))
        if conversation_id is None:
            return
        if conversation_id in intake_convs:
            pending_stops.add(conversation_id)  # (see TurnIntake.stop_requested)
        # A turn still WAITING in the runner queue leaves it
        # at once (no runner may ever take it); one a runner claimed a moment ago
        # is stopped through the bus.
        frames = await stop_queued_turn(runner, actor, conversation_id, exclude=subscriber)
        if frames is not None:
            for frame in frames:
                await _safe_send(websocket, frame)
            return
        if conversation_id in intake_convs:
            return  # the frame is still being stored: its intake ends it as stopped
        stopped = await runner.stop(TurnAddress(conversation_id), requested_by=actor.id)
        if stopped:
            return
        # A PAUSED turn has no task - Stop ends it as a
        # Stop between calls.
        frames = await stop_paused_turn(runner, actor, conversation_id, exclude=subscriber)
        if frames is None:
            # A turn whose process died answers no Stop; once its
            # heartbeat is past the dead-after bound the Stop ends it.
            frames = await stop_dead_turn(runner, actor, conversation_id, exclude=subscriber)
        if frames is not None:
            for frame in frames:
                await _safe_send(websocket, frame)
            return
        # Nothing to stop (it just ended): tell this socket where things are.
        await _send_current_state(conversation_id)

    async def _send_current_state(conversation_id: UUID) -> None:
        async with session() as db:
            owned = await load_conversation_owned_by(db, conversation_id, actor.id)
        if owned is None:
            return
        # As for a watch: the state may wait for another process.
        _spawn_state_frames(conversation_id)

    async def _on_seen(data: dict) -> None:
        # The owner has seen the conversation's latest reply
        # (opened it, or watched its turn end with the page visible): set the
        # marker and clear the dot on every device of theirs.
        conversation_id = _uuid_or_none(data.get("conversation_id"))
        if conversation_id is None:
            return
        if await mark_conversation_seen(actor.id, conversation_id):
            runner.publish_user(actor.id, seen_frame(conversation_id))

    # Devices this socket reported on (cleared when it closes: a closed socket looks at nothing).
    presence_devices: set[str] = set()

    async def _on_presence(data: dict) -> None:
        # {"device": sha256-hex of the push endpoint, "conversation_id", "visible"}: the page of a
        # device with notifications on shows the conversation (visible) or does not.
        device = data.get("device")
        if not isinstance(device, str) or not _DEVICE_HASH.fullmatch(device):
            return
        conversation_id = _uuid_or_none(data.get("conversation_id"))
        looking = conversation_id if data.get("visible") is True else None
        presence_devices.add(device)
        await push_notifications.set_presence(actor.id, device, looking)

    frame_router.frame_handlers = {
        PRESENCE_FRAME_TYPE: _on_presence,
        SEEN_FRAME_TYPE: _on_seen,
        STOP_FRAME_TYPE: _on_stop,
        WATCH_FRAME_TYPE: _on_watch,
        UNWATCH_FRAME_TYPE: _on_unwatch,
    }

    async def _on_reply(frame: dict) -> bool:
        # The soft-limit question's answer. The turn that
        # asked holds no task - the answer atomically takes the paused turn
        # (the first one wins) and starts it as a new attempt. A late answer
        # is told where the conversation is now.
        frame_type = frame.get("type")
        if frame_type not in ("tool_limit_reply", "user_choice_reply", "tool_confirm_reply"):
            return False
        # `user_choice_reply` is the answer to (or Skip of) an
        # `ask_user` question - validated and scoped to the owner in the service.
        answer_frame = {
            "user_choice_reply": answer_user_choice_question,
            "tool_confirm_reply": answer_tool_confirm_question,
        }.get(frame_type, answer_paused_question)
        took = await answer_frame(frame, runner=runner, user_id=actor.id, origin=subscriber)
        if not took:
            conversation_id = _uuid_or_none(frame.get("conversation_id"))
            if conversation_id is not None:
                await _send_current_state(conversation_id)
        return True

    frame_router.reply_hook = _on_reply

    # --- per-user relay registry wiring ------------------------------------
    # Build the relay handle (websocket + this connection's pending_replies).
    # Hook on_relay_announce so registering is deferred until the client actually
    # announces capability (only Electron sends relay_announce; web/mobile don't).
    relay_handle = RelayConnection(
        websocket=websocket, pending_replies=frame_router.pending_replies
    )
    resume_tasks: set[asyncio.Task] = set()

    def _on_relay_announce() -> None:
        relay_registry.register(str(actor.id), relay_handle)
        # The desktop is here - every turn of
        # this user that paused waiting for it resumes.
        task = asyncio.create_task(resume_desktop_paused_turns(runner=runner, user_id=actor.id))
        resume_tasks.add(task)
        task.add_done_callback(resume_tasks.discard)
        task.add_done_callback(_log_task_failure)

    frame_router.on_relay_announce = _on_relay_announce

    try:
        await frame_router.run()
    except WebSocketDisconnect:
        logger.info("WS disconnected for user %s", actor.email)
    finally:
        # Deregister before closing so any cross-connection dispatch that races
        # the teardown gets a clean "no relay" error rather than a cancelled future.
        relay_registry.deregister(str(actor.id), relay_handle)
        # A disconnect only unsubscribes this socket: a running
        # turn is the runner's, and goes on to save its answer.
        runner.unsubscribe(subscriber)
        if presence_devices:
            with contextlib.suppress(Exception):
                await push_notifications.clear_presence(actor.id, presence_devices)
        for watch_task in list(watch_tasks):
            watch_task.cancel()
        frame_router.close()


async def _intake_one_turn(
    websocket: WebSocket,
    token: str | None,
    csrf: str | None,
    data: dict,
    intake: "TurnIntake | None",
    email: str,
) -> Actor | None:
    """One frame's intake: fresh session, re-validate auth, build the effective actor
    in its own short session, store and queue the prompt. Returns the refreshed
    ``Actor``, or None when auth failed (the socket is closed)."""
    async with session() as db:
        try:
            user_row = await _auth(token, csrf, websocket, db)
        except Exception:
            logger.warning("WS per-turn auth failed for %s", email, exc_info=True)
            await _safe_send(
                websocket,
                _error_frame("session_expired", "Session expired; please sign in again"),
            )
            await _safe_close(websocket, code=4001, reason="Session expired")
            return None
        # Never on the turn's `db`: a query there, right after _auth, would keep its
        # connection checked out while a seam session opens on top.
        actor = await _effective_actor(user_row)
        try:
            await _process_turn(websocket, user_row, db, data, None, intake=intake, actor=actor)
        except ConversationTurnInProgressError:
            await _safe_send(websocket, _error_frame("turn_in_progress", TURN_IN_PROGRESS_DETAIL))
        return actor


async def _effective_actor(user_row: "User") -> Actor:
    """The turn's ``Actor`` (effective role / DEBUG / usage) built in its OWN short
    session, released before anything else opens - one pooled connection at a time."""
    async with session() as flags_db:
        return await Actor.for_user(flags_db, user_row)


async def _process_turn(
    websocket: WebSocket,
    user_row: "User",
    db: "AsyncSession",
    data: dict,
    pending_replies: PendingReplyRegistry | None = None,
    *,
    ctx: TurnContext | None = None,
    intake: "TurnIntake | None" = None,
    actor: Actor | None = None,
) -> None:
    """Process one chat turn: its first persona's step, then - while the router decides
    another of the conversation's personas is needed (``chat_max_personas_per_turn``) - each
    next one, every step with its own answer, audit row and frames
    (``_process_turn_once``). The prompt's claim is kept from step to step, so no
    other attempt can start between them; Stop, a pause and a failure end the chain at
    their step (the earlier bubbles stay)."""
    if actor is None:
        actor = await _effective_actor(user_row)
    if ctx is None:
        ctx = _NullTurnContext(websocket, pending_replies)
    pending: _ChainContinue | None = None
    step_data = data
    chain_started = time.monotonic()
    shutdown_cancel = False
    try:
        while True:
            # The claim stays in `pending` until the step returns: a step that leaves early
            # (a refusal before it stored anything) or is cancelled must not leak it.
            try:
                returned = await _process_turn_once(
                    websocket,
                    user_row,
                    db,
                    step_data,
                    pending_replies,
                    ctx=ctx,
                    intake=intake,
                    actor=actor,
                )
            except asyncio.CancelledError:
                # A cancel that landed before the step's own guarded block (its prelude):
                # nothing there resets the session the cancelled statement left. A Stop ends
                # the attempt below; the process shutting down hands it back.
                await _recover_session(db)
                shutdown_cancel = ctx.hands_back and not ctx.stop_requested
                raise
            if returned is None:
                # The step ended or paused the attempt itself, or left early without doing
                # either: the end below only touches an attempt still marked running.
                return
            pending = returned
            active = await user_is_active(db, actor.id)
            if db.in_transaction():
                # The read leaves ``db`` holding a connection; the next step's seam sessions
                # must not open on top of it.
                await db.commit()
            if not active:
                return  # the employee was deactivated meanwhile: the chain ends here
            if ctx.stop_pending or ctx.stop_requested:
                # A Stop that arrived while the step stored its outcome ends the chain here.
                return
            if time.monotonic() - chain_started > CHAT_CHAIN_MAX_SECONDS:
                # No new step starts once the turn has run this long; the answers written stay.
                return
            # The next step is begun in the SAME breath as the Stop check above (no await
            # between): a Stop that lands from here on cancels the step instead of being
            # remembered and then cleared.
            ctx.begin_step()
            step_data = {
                "message": "",
                "conversation_id": str(pending.conversation_id),
                "run_queued": {
                    "message_id": str(pending.message_id),
                    "claim": str(pending.claim),
                    "kind": "chain",
                },
                "detailed_view": bool(data.get("detailed_view")),
                "debug": data.get("debug") is True,
            }
            intake = None
    finally:
        if pending is not None:
            if shutdown_cancel:
                # The runner is shutting down: the turn goes back on the queue and its next
                # step starts on another runner (a no-op if the step already handed it back).
                await _hand_back_and_announce(
                    actor.id, pending.conversation_id, pending.message_id, pending.claim
                )
            # The claim of the step before, ended unless the step ended, paused or handed back
            # itself (guarded by the claim and by the attempt still running).
            await end_turn_attempt(pending.message_id, pending.claim, only_if_running=True)


async def _process_turn_once(
    websocket: WebSocket,
    user_row: "User",  # ORM row, bound to `db` — see _auth's docstring
    db: "AsyncSession",  # from the seam — held for the whole turn (see _handle_chat)
    data: dict,
    pending_replies: PendingReplyRegistry | None = None,
    *,
    ctx: TurnContext | None = None,
    intake: "TurnIntake | None" = None,
    actor: Actor | None = None,
) -> _ChainContinue | None:
    """Process a single chat turn - run by the turn runner (one STEP of it: the persona
    that answers; ``_process_turn`` loops over a chained turn's steps). Returns the claim to
    keep when another persona may be asked next, else None.

    With *intake* (the receiving process: a socket's frame), this runs
    only the FRONT of the turn - validation, the conversation, the stored and
    claimed prompt, the bound files - and then puts the attempt on the runner
    queue (``_queue_attempt``) and returns; no model is called here. A frame
    with ``run_queued`` (built by ``run_claimed_turn`` from the queue row, on the
    runner that claimed it) runs the REST: it reloads the stored prompt, its
    files and its checkpoint like a Retry/Continue does. With neither (a direct
    call, tests) it does both, inline.

    *websocket* is the turn's frame sink (``ctx.sink``: an object with
    ``send_json``, which never raises - the turn does not depend on a viewer);
    *ctx* is the runner's view of the turn (its queue slot, Stop, the
    conversation it watches). Called directly with neither (tests), frames go
    straight to *websocket* and there is no queue and no Stop.

    *user_row* is read exactly once, here at the top, into a frozen ``Actor``
    — nothing below touches the ORM row. The row is bound to
    *db*, and every error path below rolls *db* back before persisting the
    error reply; a rollback expires every instance the session holds, so a
    later ``user.id`` lazy-loaded on an async session (``MissingGreenlet``),
    escaped the handler, and the failed turn's audit row was never written.
    The same holds for the conversation: its id is captured as ``conv_id``
    the moment it is created or loaded, and the error path uses only that.
    """
    # The effective actor is computed once per turn by the caller (never on an idle *db*:
    # a query there would hold its connection while a seam session opens on top).
    # A direct call without one (tests) gets it from a short seam session.
    if actor is None:
        actor = await _effective_actor(user_row)
    if ctx is None:
        ctx = _NullTurnContext(websocket, pending_replies)

    # --- a Continue of a cut-off answer -------------------------------
    if data.get("continue_of"):
        await _process_continue(websocket, actor, db, data, ctx=ctx, intake=intake)
        return

    # --- a retry of a stored prompt --------
    # `retry_of` names the conversation's latest user message: nothing new
    # is stored, and the prompt's text and attachments are read back from
    # it below (`load_retry_target`) — the frame's own `message` and
    # `attachment_ids` are ignored.
    retry_of: UUID | None = None
    if data.get("retry_of"):
        try:
            retry_of = UUID(str(data.get("retry_of")))
        except (ValueError, AttributeError, TypeError):
            await _safe_send(websocket, _error_frame("invalid_input", "Invalid retry_of"))
            return
    # `resume_of` is a retry of the same stored prompt that
    # replays the failed attempt's tool calls instead of running them again:
    # it shares everything of the retry path below (`retry_of` is set to its
    # prompt id) and differs at the prompt's load, the Supervisor's input
    # and the turn's closing storage. Never together with `retry_of`.
    resuming = False
    if data.get("resume_of"):
        if retry_of is not None:
            await _safe_send(
                websocket, _error_frame("invalid_input", "retry_of and resume_of together")
            )
            return
        try:
            retry_of = UUID(str(data.get("resume_of")))
        except (ValueError, AttributeError, TypeError):
            await _safe_send(websocket, _error_frame("invalid_input", "Invalid resume_of"))
            return
        resuming = True

    # --- a PAUSED turn's new attempt -----------------------
    # `resume_paused` is built by the server (`chat_pauses`), never read from a
    # client frame that the router classifies as a turn: the prompt and the
    # claim the answer (or the desktop) already took. It continues the same
    # stored prompt from its checkpoint exactly like `resume_of`, minus the
    # eligibility check and the claim (both already done, atomically).
    paused_claim: UUID | None = None
    paused_answer: str | None = None
    raw_paused = data.get("resume_paused")
    if isinstance(raw_paused, dict) and retry_of is None:
        retry_of = _uuid_or_none(raw_paused.get("message_id"))
        paused_claim = _uuid_or_none(raw_paused.get("claim"))
        if retry_of is None or paused_claim is None:
            await _safe_send(websocket, _error_frame("invalid_input", "Invalid resume_paused"))
            return
        answer = raw_paused.get("answer")
        paused_answer = answer if answer in PAUSED_ANSWERS else None
        resuming = True

    # --- an attempt claimed from the runner queue -----------
    # Built by `run_claimed_turn` from the queue row, never by a client: the
    # prompt and the claim this runner holds, how the attempt began (`kind`) and
    # how a paused question was answered. It runs the stored prompt exactly like
    # a retry/resume does - nothing new is stored - from its checkpoint when it
    # has one.
    queued_claim: UUID | None = None
    queued_kind: str | None = None
    raw_queued = data.get("run_queued")
    if isinstance(raw_queued, dict) and retry_of is None:
        retry_of = _uuid_or_none(raw_queued.get("message_id"))
        queued_claim = _uuid_or_none(raw_queued.get("claim"))
        if retry_of is None or queued_claim is None:
            await _safe_send(websocket, _error_frame("invalid_input", "Invalid run_queued"))
            return
        queued_kind = str(raw_queued.get("kind") or "prompt")
        answer = raw_queued.get("answer")
        paused_answer = answer if answer in PAUSED_ANSWERS else None
        resuming = queued_kind in ("resume", "paused")
    # The next persona of a chained turn: the same prompt and claim, no checkpoint, the slot
    # of the step before.
    is_chain_step = queued_kind == "chain"
    # An attempt that continues a turn already begun (answered pause,
    # or put back on the queue after its runner died) streams from offset 0 again.
    # Any claimed attempt that carries an earlier attempt's frame id
    # (`paused_turn_id`) is a rerun: a tool-less answer handed back mid-stream has
    # no checkpoint, yet restarts at offset 0 under the same turn id.
    resumed_attempt = queued_claim is not None and (
        queued_kind == "paused"
        or bool(data.get("continued"))
        or isinstance(data.get("paused_turn_id"), str)
    )

    # --- input validation (early exits before any ContextVars are set) -----------
    message = (data.get("message") or "").strip()
    if not message and retry_of is None:
        await _safe_send(websocket, _error_frame("empty_message", "Empty message"))
        return

    client_wants_trace = bool(data.get("detailed_view", False))

    conversation_id_raw = data.get("conversation_id")
    conversation_id: UUID | None = None
    if conversation_id_raw:
        try:
            conversation_id = UUID(str(conversation_id_raw))
        except (ValueError, AttributeError):
            await _safe_send(
                websocket,
                _error_frame("invalid_input", "Invalid conversation_id"),
            )
            return
    if retry_of is not None and conversation_id is None:
        await _safe_send(websocket, _retry_refusal_frame(resuming))
        return

    # --- parse persona selection ---------------
    # Meaningful ONLY on the first-turn frame (conversation_id absent — the frame
    # that creates the conversation). Parsed/validated ONLY in that case — a
    # later turn (one that already carries a real `conversation_id`) never even
    # looks at `persona_ids`, so a malformed value there is silently ignored
    # rather than aborting the turn (see ChatIncomingMessage's docstring).
    #
    # Required: there is no automatic mode
    # across all personas any more, so a first frame that selects none is
    # refused before anything is created.
    persona_ids: list[UUID] = []
    if conversation_id is None:
        persona_ids_raw = data.get("persona_ids") or []
        try:
            persona_ids = [UUID(str(pid)) for pid in persona_ids_raw]
        except (ValueError, AttributeError, TypeError):
            await _safe_send(
                websocket,
                _error_frame("invalid_input", "Invalid persona_ids"),
            )
            return
        if not persona_ids:
            await _safe_send(
                websocket,
                _error_frame("persona_required", "Choose a persona to start a conversation."),
            )
            return
        # Cap the list length — before any DB work
        # (validation fetches one Persona row per id; persistence inserts
        # one conversation_personas row per id), same shape as the
        # attachment-count/size caps just below.
        if len(persona_ids) > MAX_CONVERSATION_PERSONAS:
            await _safe_send(
                websocket,
                _error_frame(
                    "invalid_input",
                    (f"Too many personas selected (max {MAX_CONVERSATION_PERSONAS})"),
                ),
            )
            return

    # --- parse an invoked skill ----------------
    # Optional, one turn only: the `/` picker's choice. Validated against
    # the conversation's live selection inside `Supervisor.run`
    # (`skill_not_invocable` when no live-selected persona offers it).
    skill_id: UUID | None = None
    if data.get("skill_id"):
        try:
            skill_id = UUID(str(data.get("skill_id")))
        except (ValueError, AttributeError, TypeError):
            await _safe_send(
                websocket,
                _error_frame("invalid_input", "Invalid skill_id"),
            )
            return

    # --- the client's own turn id -----
    # Optional and opaque: echoed as `turn_id` on this prompt's frames. A
    # value that is not a short id (letters, digits, `-`, `_`; at most
    # CLIENT_TURN_ID_MAX_LEN) is ignored — the audit id is used instead.
    raw_turn_id = data.get("client_turn_id")
    if (paused_claim is not None or queued_claim is not None) and isinstance(
        data.get("paused_turn_id"), str
    ):
        # A resumed attempt keeps the earlier attempt's frame id.
        raw_turn_id = data["paused_turn_id"]
    client_turn_id: str | None = (
        raw_turn_id
        if isinstance(raw_turn_id, str) and _CLIENT_TURN_ID_RE.fullmatch(raw_turn_id)
        else None
    )

    # --- files: `attachment_ids` only ----------------------------------------------
    # The inline base64 `attachments` frame field is retired: files
    # go through the upload route. A frame that still carries one is refused
    # before anything is stored.
    if data.get("attachments"):
        await _safe_send(
            websocket, _error_frame("invalid_input", INLINE_ATTACHMENTS_RETIRED_DETAIL)
        )
        return

    # (decoded_bytes, media_type, filename | None) per attachment: filled from
    # the bound uploads below, or from the stored message on a retry.
    raw_files: list[tuple[bytes, str, str | None]] = []

    # --- uploaded files named by the frame ---------------------
    # `attachment_ids`: pending uploads made through the upload route, bound to
    # this message once it is stored. Checked now, before anything is stored.
    pending_uploads: list[PendingUpload] = []
    raw_attachment_ids = (data.get("attachment_ids") or []) if retry_of is None else []
    if raw_attachment_ids:
        try:
            requested_ids = [UUID(str(x)) for x in raw_attachment_ids]
        except (ValueError, AttributeError, TypeError):
            await _safe_send(websocket, _error_frame("invalid_input", "Invalid attachment_ids"))
            return
        try:
            pending_uploads = await validate_pending_uploads(
                actor.id, conversation_id, requested_ids
            )
            if sandbox_only_in(pending_uploads) and not await conversation_files_allowed(
                actor.id, conversation_id=conversation_id, persona_ids=persona_ids
            ):
                raise AttachmentValidationError(
                    "This file type can be attached only to a conversation with a persona "
                    "that has an execution environment or a service."
                )
        except (ValidationError, AttachmentValidationError) as exc:
            await _safe_send(websocket, _error_frame("invalid_attachment", str(exc)))
            return

    # --- capability gate: reject attachments no answering model can read ---------
    # This check runs BEFORE persisting anything so aborted turns leave no orphan rows.
    # A persona answers its own turns, so the models that
    # must declare the attachment's modality are the candidate personas'
    # (the live selection, or the first turn's picks; an invoked skill's
    # override when set) — refused only when NONE of them does. The run
    # that answers re-checks its own model (`PersonaSubagent.run`). A retry
    # runs the same gate on its stored attachments, once they are read back.
    refusal = await _attachment_modality_refusal(
        actor.id,
        [*raw_files, *[(b"", p.media_type, p.filename) for p in pending_uploads]],
        conversation_id=conversation_id,
        persona_ids=persona_ids,
        skill_id=skill_id,
    )
    if refusal is not None:
        await _safe_send(websocket, _error_frame(*refusal))
        return

    # --- per-turn request ID and debug gate (set before outer finally) -----------
    _rid_token = request_id_ctx.set(str(uuid4()))

    # The per-user debug grant is the only gate — `actor` was
    # built from this turn's freshly loaded row, so a revoked grant stops
    # debug on the next turn. The request is the frame's own `debug` field
    # (`ChatIncomingMessage.debug`), so the client's switch applies from the
    # next message, with no reconnect.
    dbg_token = None
    if debug_payloads_allowed(actor, requested=data.get("debug") is True):
        logger.info("Debug payload streaming enabled for user %s (session)", actor.email)
        dbg_token = debug_mode_ctx.set(True)

    # The prompt this turn claimed (stored
    # with its first heartbeat, or claimed by `load_retry_target`) and the
    # claim's token, until the attempt is ended. Every exit ends it — the
    # inner `finally` once the turn has run, the outer one for a refusal or
    # failure before that — so no phantom "running" outlives the turn. The
    # token keys every beat and the end write to THIS claim, so an older
    # attempt can never refresh or end a newer one.
    claim: tuple[UUID, UUID] | None = None

    try:
        # --- validate persona selection before creating anything -----------
        # Only meaningful on the first-turn frame — see ChatIncomingMessage's
        # docstring. Validated (and, on success, held for persistence below)
        # BEFORE the conversation is created, so an invalid selection never
        # leaves behind an orphan empty conversation.
        validated_personas: list = []
        if conversation_id is None:
            selection = await resolve_validated_persona_selection(db, actor.id, persona_ids)
            if selection is None:
                await _safe_send(
                    websocket,
                    _error_frame("invalid_input", PERSONA_SELECTION_UNAVAILABLE_DETAIL),
                )
                return  # outer finally resets _rid_token + dbg_token
            validated_personas = selection

        # --- create or load conversation -----------------------------------------
        if conversation_id is None:
            conversation = await create_conversation(db, actor.id)
            conv_id = conversation.id
            ctx.bind_conversation(conv_id)
            await persist_conversation_personas(db, conv_id, validated_personas)
            # Carry the just-committed selection on the frame itself — server-authoritative, so the
            # client
            # never has to reconstruct it from a later ConversationDetail
            # fetch (which it deliberately skips while this conversation's
            # first turn is still in flight — see ChatScreen.tsx). Every
            # entry is available=True: `validated_personas` was proven
            # accessible to this user a few queries earlier.
            await _safe_send(
                websocket,
                {
                    "type": "conversation_created",
                    "conversation_id": str(conv_id),
                    "personas": [
                        {"id": str(p.id), "name": p.name, "icon_url": p.icon_url}
                        for p in validated_personas
                    ],
                },
            )
            # The user's other tabs add it to their sidebars.
            get_turn_runner().publish_user(actor.id, added_frame(conv_id))
        else:
            conversation = await load_conversation_owned_by(db, conversation_id, actor.id)
            if conversation is None:
                await _safe_send(
                    websocket,
                    _error_frame("not_found", "Conversation not found"),
                )
                return  # outer finally resets _rid_token + dbg_token
            conv_id = conversation.id
            ctx.bind_conversation(conv_id)
            # A conversation with no
            # persona the user can still reach is refused BEFORE anything
            # is persisted — no stored message + error reply per attempt.
            # An automation's monitoring conversation (never selected) is
            # read only and gets its own copy — no re-pick offered.
            state = await selection_state(db, actor.id, conv_id)
            if state != "live":
                if state == "dropped_out":
                    detail = PERSONA_REQUIRED_DROPPED_OUT_DETAIL
                elif await is_monitoring_conversation(db, conv_id):
                    detail = PERSONA_REQUIRED_MONITORING_DETAIL
                else:
                    detail = PERSONA_REQUIRED_NEVER_SELECTED_DETAIL
                await _safe_send(
                    websocket,
                    _error_frame("persona_required", detail),
                )
                return  # outer finally resets _rid_token + dbg_token

        # Sizes of bound sandbox-only files (their bytes are not held here).
        bound_sizes: dict[int, int] = {}
        resume_seed: ResumeState | None = None
        if retry_of is not None:
            # --- a retry: reuse the stored prompt -----
            # Nothing is stored: the message's text and its stored attachments
            # are read back. Refused, storing nothing, unless it is this
            # user's latest user message in this conversation.
            try:
                if queued_claim is not None:
                    # the attempt a runner claimed from the queue.
                    (
                        retried,
                        message,
                        raw_files,
                        claim_token,
                        resume_seed,
                    ) = await load_queued_target(
                        db,
                        conv_id,
                        actor.id,
                        retry_of,
                        queued_claim,
                        kind=queued_kind or "prompt",
                        continued=bool(data.get("continued")),
                    )
                    if resume_seed is not None:
                        resume_seed = replace(resume_seed, pause_answer=paused_answer)
                        skill_id = resume_seed.skill_id
                elif resuming and paused_claim is not None:
                    (
                        retried,
                        message,
                        raw_files,
                        claim_token,
                        resume_seed,
                    ) = await load_paused_resume_target(
                        db, conv_id, actor.id, retry_of, paused_claim
                    )
                    resume_seed = replace(resume_seed, pause_answer=paused_answer)
                    skill_id = resume_seed.skill_id
                elif resuming:
                    (
                        retried,
                        message,
                        raw_files,
                        claim_token,
                        resume_seed,
                    ) = await load_resume_target(db, conv_id, actor.id, retry_of)
                    # The attempt's own skill, whatever the frame says.
                    skill_id = resume_seed.skill_id
                else:
                    retried, message, raw_files, claim_token = await load_retry_target(
                        db, conv_id, actor.id, retry_of
                    )
                claim = (retried.id, claim_token)
            except RetryNotAllowed as exc:
                logger.info(
                    "%s %s refused for user %s: %s",
                    "resume_of" if resuming else "retry_of",
                    retry_of,
                    actor.id,
                    exc,
                )
                if paused_claim is not None or queued_claim is not None:
                    # A paused (or queued) turn that can no longer be resumed
                    # ends failed, offering Retry (its claim is ended). The reason
                    # is stored as an error reply with its audit row, so a reload
                    # shows it. Nothing is touched when
                    # the frame does not name a prompt of this conversation.
                    if not isinstance(exc, PausedTargetMismatch):
                        # (stored first: the reply reads the step the prompt still names)
                        await _store_paused_resume_failure(db, actor, conv_id, retry_of)
                        await end_turn_attempt(retry_of, paused_claim or queued_claim)
                    await _safe_send(
                        websocket,
                        _error_frame(
                            "paused_resume_failed",
                            PAUSE_UNAVAILABLE_DETAIL,
                            user_message_id=retry_of,
                        ),
                    )
                else:
                    await _safe_send(websocket, _retry_refusal_frame(resuming))
                return  # outer finally resets _rid_token + dbg_token
            if db.in_transaction():
                # A Retry, a resume or a later chain step has only read on ``db`` so far, which
                # leaves its connection checked out; the seam sessions below must not open on
                # top of it.
                await db.commit()
            refusal = await _attachment_modality_refusal(
                actor.id, raw_files, conversation_id=conv_id, persona_ids=[], skill_id=skill_id
            )
            if refusal is not None:
                await _safe_send(websocket, _error_frame(*refusal))
                return  # outer finally resets _rid_token + dbg_token
            # The history stops before the retried message: the prompt is the
            # model input once, and any failed attempt's error reply after it
            # stays out of the history (it remains stored, as the record).
            history = (
                []
                if intake is not None
                else await load_history_for_llm(
                    db, conv_id, actor.id, before_sequence=retried.sequence
                )
            )
            user_message = retried
        else:
            # --- load history before persisting so current message is not included
            # (an intake loads none: the runner that claims the turn does)
            history = (
                [] if intake is not None else await load_history_for_llm(db, conv_id, actor.id)
            )

            # --- persist user message before LLM call ----------------------------
            try:
                # The saved draft goes with a prompt that is
                # KEPT. With files to bind the prompt can still be taken back
                # (below), so the draft is removed only after the binding.
                user_message = await persist_user_message(
                    db,
                    conversation,
                    message,
                    with_heartbeat=True,
                    clear_draft=not pending_uploads and data.get("keep_draft") is not True,
                )
            except ConversationTurnInProgressError as exc:
                # The conversation's turn runs (or waits) on
                # another process - one turn at a time, wherever it runs.
                await _safe_send(
                    websocket, _error_frame("turn_in_progress", TURN_IN_PROGRESS_DETAIL)
                )
                if exc.requeued:
                    # The turn found there had lost its runner and this prompt put
                    # it back on the queue: say so, wake the runners.
                    await announce_dead_turns(get_turn_runner(), exc.requeued)
                return  # outer finally resets _rid_token + dbg_token
            claim = (user_message.id, user_message.heartbeat_claim)

            # --- bind the uploaded files --------------------------
            # Already stored (encrypted) by the upload route; the bytes are read
            # back below for the LLM call.
            if pending_uploads:
                try:
                    await bind_pending_uploads(
                        user_id=actor.id,
                        conversation_id=conv_id,
                        message_id=user_message.id,
                        attachment_ids=[p.attachment_id for p in pending_uploads],
                    )
                except ValidationError as exc:
                    # The prompt was stored a moment ago and cannot be sent
                    # without its files: take it back, so no orphan prompt
                    # (and no unanswered "running" turn) is left.
                    await discard_user_message(db, conversation, user_message)
                    await _safe_send(websocket, _error_frame("invalid_attachment", str(exc)))
                    return  # outer finally resets _rid_token + dbg_token
                # A stale draft is harmless: this clean-up must never fail the
                # turn. In a savepoint, so a failure rolls back only the delete
                # and expires none of the loaded rows the turn still reads.
                try:
                    async with db.begin_nested():
                        await delete_conversation_draft(db, conv_id, commit=False)
                except Exception:
                    logger.warning("Could not remove the saved draft (conversation_id=%s)", conv_id)
                await db.commit()
                # What the turn works with: readable files' bytes (for the
                # model and `<attachment:N>`), nothing for sandbox-only ones.
                # (An intake reads none: the runner reads them from the blob
                # store, like a Retry.)
                for upload in [] if intake is not None else pending_uploads:
                    if is_sandbox_only_media_type(upload.media_type):
                        bound_sizes[len(raw_files)] = upload.byte_size
                        raw_files.append((b"", upload.media_type, upload.filename))
                        continue
                    stored = await read_conversation_attachment(
                        conversation_id=conv_id,
                        user_id=actor.id,
                        attachment_id=upload.attachment_id,
                    )
                    raw_files.append(
                        (stored.data if stored else b"", upload.media_type, upload.filename)
                    )
        # Captured as a scalar: an error path's rollback expires
        # the row. Sent on the frames a retry starts from (`error`,
        # `needs_consent`, `needs_credential`) so the client can name it in
        # `retry_of`.
        user_message_id: UUID = user_message.id
        user_message_sequence: int = user_message.sequence
        # --- the receiving process queues the attempt and is done --------
        if intake is not None:
            assert claim is not None
            if resuming and paused_claim is None and resume_seed is not None:
                # A Continue (`resume_of`): the stored tool calls of the failed
                # attempt become the attempt's checkpoint on the prompt, so the
                # runner that claims it - and a Stop while it waits - read the
                # one place every resumed attempt keeps them.
                stored_seed = resume_storable(replace(resume_seed, pause=None, pause_answer=None))
                if stored_seed is not None:
                    await write_turn_checkpoint(user_message_id, claim[1], actor.id, stored_seed)
            request = {
                "kind": (
                    "paused"
                    if paused_claim is not None
                    else "resume"
                    if resuming
                    else "retry"
                    if retry_of is not None
                    else "prompt"
                ),
                "detailed_view": client_wants_trace,
                "debug": data.get("debug") is True,
                "skill_id": str(skill_id) if skill_id is not None else None,
                "client_turn_id": client_turn_id,
                "answer": paused_answer,
            }
            if await _queue_attempt(intake, actor, conv_id, user_message_id, claim[1], request):
                # Handed to the queue: the runner that claims it owns the
                # attempt from here and ends it.
                claim = None
            else:
                error = _error_frame(
                    "internal_error",
                    "Your message could not be queued. Please try again.",
                    user_message_id=user_message_id,
                )
                await _safe_send(websocket, error)
            return  # outer finally ends the attempt that was not queued

        # Where a chained turn stands: which step this run is, the answers before it, and
        # (a Retry of a failed step) the persona it had routed to. A prompt with no reply
        # yet - every single-persona turn - is step 0.
        chain_state = (
            await load_chain_state(db, conv_id, user_message, actor.id)
            if retry_of is not None
            else ChainState()
        )
        if (
            resume_seed is not None
            and chain_state.step >= 1
            and resume_seed.persona_id in chain_state.used_persona_ids
        ):
            # A checkpoint an earlier step left (a requeue between two steps): its persona has
            # answered already, so it seeds nothing of this step - not its writes, files or skill.
            resume_seed = None
            skill_id = None
        # The admin's most personas per turn; 1 = a turn is answered by one persona.
        chain_cap = await get_chat_max_personas_per_turn(db)
        # Chained: the admin allows several personas, no skill is invoked and the conversation
        # still selects more than one the user can reach. Otherwise the run is a single
        # persona's, exactly as before chaining - a stored first answer changes nothing - and a
        # later step of a chain that began is closed, not answered again as a new bubble.
        chainable_turn = (
            chain_cap > 1
            and skill_id is None
            and await live_persona_count(db, conv_id, actor.id) > 1
        )
        # These reads leave ``db`` inside a transaction with its connection checked out; end it
        # before the seam sessions below open on top (a turn holds one pooled connection).
        if db.in_transaction():
            await db.commit()
        if not chainable_turn and not chain_state.closing:
            marked_step = (
                await prompt_step_marker(db, user_message.id) if resume_seed is not None else 0
            )
            if marked_step >= 1:
                # A paused or failed later step answered after the turn stopped being chainable
                # (the cap set to 1, a persona deselected): its stored replies hold no step yet
                # to say so, but the prompt's marker (a pause keeps it) does - it is a later
                # step of a chain that began, closed, not run as the first persona's answer.
                chain_state = replace(chain_state, closing=True, step=marked_step)
            else:
                chain_state = ChainState()
        chain_step_index = chain_state.step
        # What the step's own writers read: the persona the Supervisor picked.
        chain_run = (
            ChainRun(
                step=chain_state.step,
                cap=chain_cap,
                answers=chain_state.answers,
                forced_persona_id=chain_state.failed_persona_id,
                fresh=is_chain_step,
                closing=chain_state.closing,
            )
            if chainable_turn or chain_state.closing
            else None
        )

        # --- build BinaryContent list for the LLM --------------------------------
        # current-turn attachments only (history replay is deferred).
        # A sandbox-only file (a type no model reads) is NEVER
        # part of it: the model gets its name, size and token, not its bytes.
        binary_attachments: list[BinaryContent] = [
            BinaryContent(data=raw_bytes, media_type=media_type)
            for raw_bytes, media_type, _fn in raw_files
            if not is_sandbox_only_media_type(media_type)
        ]

        # --- build AttachmentRef list for tool-argument substitution --
        # Separate from binary_attachments (the *answering*-call payload, unchanged):
        # AttachmentRef is a plain data structure that never becomes LLM
        # prompt content. It carries the filename (BinaryContent does not) so the
        # subagent's marker can name the real file instead of the model inventing
        # one, and it is threaded through Supervisor.run -> PersonaSubagent.run for
        # token substitution immediately before MCP dispatch. It also
        # carries the stored row's id (what an environment copies into /work/in),
        # holds no bytes for a sandbox-only file, and — when the conversation has
        # an execution environment — names earlier attachments after this turn's
        # so `import_attachment` can reach them.
        attachment_refs: list[AttachmentRef] = await _build_attachment_refs(
            actor.id, conv_id, user_message_id, raw_files, bound_sizes
        )

        # --- resolve clarification state -----------------------------------------
        # Cleared only once the turn has an answer (below): a
        # failed answer to a clarifying question keeps the question pending,
        # so its retry is framed the same way.
        effective_message = message
        answers_clarification = conversation.pending_clarification is not None
        if answers_clarification:
            pc = conversation.pending_clarification
            effective_message = (
                f"The user originally asked: '{pc['original_message']}'. "
                f"They were asked to clarify: '{pc['question']}'. "
                f"They now answered: '{message}'."
            )

        # --- detailed view gate --------------------------------------------------
        stream_trace = _should_stream(await get_detailed_view_mode(), client_wants_trace)

        # --- set up per-turn streaming ContextVars -------------------------------
        audit_event_id = uuid4()
        # The per-turn frames carry
        # the CLIENT's own turn id when the frame sent one, so its
        # `frame.turn_id !== turnId` guard matches and streamed chunks render;
        # an older client that sends none gets the audit id, as before. The
        # audit id stays the audit/trace key — only the frame field echoes.
        frame_turn_id = client_turn_id or str(audit_event_id)

        async def _turn_send(ws: WebSocket, frame: dict) -> None:
            await _safe_send(ws, {**frame, "turn_id": frame_turn_id})

        # The explicitly mutating tools this turn dispatches —
        # recorded by the subagent (`turn_dispatched_writes`), read by a
        # failed turn's `error` frame below.
        dispatched_writes = TurnWrites()
        writes_token = turn_dispatched_writes.set(dispatched_writes)
        if resume_seed is not None:
            # The earlier attempt's writes still count - a Continue
            # that fails or pauses must not hide them from ↻ Retry's confirm
            # or from an automatic resend after consent.
            dispatched_writes.seed(resume_seed.writes)
        # The persona and tool calls the turn gathers, read by the
        # failure path below to keep them for a Continue.
        gathered_turn = TurnGathered(
            can_pause=ctx.can_pause, conversation_id=conv_id, prompt_id=user_message_id
        )
        gathered_token = turn_gathered.set(gathered_turn)
        # The models the turn actually called, for its audit row.
        models_record = TurnModels()
        models_token = turn_models.set(models_record)
        # The code the turn failed with (set by `_queue_turn_error`), and the
        # class name of the exception being handled when it was set.
        turn_error_code: str | None = None
        turn_error_type: str | None = None
        # The turn's closing frame (`error`, `needs_consent`,
        # `needs_credential`) is queued and sent only after the error reply
        # is stored and the audit row scheduled (the `finally` below), so the
        # client never sees the turn end before the server has recorded it.
        closing_frames: list[dict] = []
        # True once the answer is stored: a failure after that point is not
        # retryable (the prompt is answered; a retry would be refused).
        answer_stored = False
        # A Stop that reaches a call in a sandbox with background processes restarts them: the
        # dispatch sets this (``environment_dispatch``'s cancel path), the closing frames and the
        # stopped trace row say so, and the bubble shows one quiet line.
        daemons_restarted: list[bool] = [False]

        def _queue_turn_error(code: str, detail: str) -> None:
            nonlocal turn_error_code, turn_error_type
            turn_error_code = code
            # The exception's CLASS name for the audit row, never its text.
            handled = sys.exc_info()[1]
            turn_error_type = type(handled).__name__ if handled is not None else None
            # The code is recorded with the attempt, so a
            # reloaded prompt's ↻ Retry is decided by the same table
            # (`retry_eligibility`); the invoked skill rides along for a
            # failure before routing recorded it.
            write_trace_event(
                audit_event_id,
                TURN_ERROR_TRACE_SEQUENCE,
                TraceEventType.TURN_ERROR,
                "chat",
                {"code": code, **({"skill_id": str(skill_id)} if skill_id else {})},
            )
            closing_frames.append(
                _error_frame(
                    code,
                    detail,
                    user_message_id=user_message_id,
                    wrote_tools=dispatched_writes.labels,
                    retryable=False if answer_stored else None,
                    skills_changed=collector.skills_changed,
                    workspace_daemons_restarted=code == "stopped" and daemons_restarted[0],
                )
            )

        def _pause_frame(frame: dict) -> dict:
            # A pause carries the same retry fields as an error —
            # the client's resend names `user_message_id`, and must not
            # re-run the prompt silently when it already dispatched a write.
            return {
                **frame,
                "user_message_id": str(user_message_id),
                "retryable": True,
                "wrote_tools": dispatched_writes.labels,
                # A turn can write a skill and then pause.
                "skills_changed": collector.skills_changed,
            }

        # The callback is now ALWAYS set (not
        # gated on stream_trace/debug like every other trace event) so
        # `_send_trace_frame` can emit a dedicated `consult` frame for
        # `persona_consulted` on every turn regardless of detailed-view mode
        # — the handoff divider is a normal-view element (`UX.md` "Chat —
        # Handoff"). `should_stream_trace` still gates the ordinary
        # `trace_event` frame exactly as before.
        should_stream_trace = stream_trace or dbg_token is not None
        cb_token = _trace_stream_cb.set(
            partial(_send_trace_frame, websocket, should_stream_trace, turn_id=frame_turn_id)
        )
        progress = _ProgressSender(websocket, frame_turn_id)
        progress_token = _progress_cb.set(progress)
        # The answer text written so far (since the last tool call
        # or stream reset) is kept beside the frames - what a Stop saves as the
        # stopped answer.
        streamed_text: list[str] = []
        # Characters streamed since the turn began or its last `stream_reset`
        # (never cleared by a tool round): each chunk frame says where it starts.
        streamed_chars = 0

        async def _chunk(content: str) -> None:
            nonlocal streamed_chars
            offset = streamed_chars
            streamed_chars += len(content)
            await _send_chunk_frame(websocket, frame_turn_id, content, offset)
            progress.reset()
            streamed_text.append(content)

        # An answer that drops mid-stream is reset on the client
        # (awaited, before the regenerated answer's first chunk).
        async def _reset(reason: str, model: str) -> None:
            nonlocal streamed_chars
            await _send_stream_reset_frame(websocket, frame_turn_id, reason, model)
            progress.reset()
            streamed_text.clear()
            streamed_chars = 0

        chunk_cb_token = _text_chunk_cb.set(_chunk)
        reset_cb_token = _stream_reset_cb.set(_reset)
        _DispatchCbType = Callable[
            [UUID, str, str, dict, str, list[str], dict | None], Awaitable[dict]
        ]
        # Route via the per-user relay registry so the dispatch reaches the
        # user's Electron desktop regardless of which shell is running the turn.
        _dispatch_cb: _DispatchCbType = partial(
            _dispatch_local_tool_via_relay, actor.id, can_pause=ctx.can_pause
        )
        dispatch_cb_token = _local_dispatch_cb.set(_dispatch_cb)
        # The turn's environment sessions belong to its
        # conversation, and a session start waiting on the runner tells the
        # employee through `environment_status` frames.
        owner_token = turn_session_owner.set(SessionOwner(conversation_id=conv_id))
        # Files the turn's environment calls deliver out of
        # /work/out are held here until the reply is stored.
        collector = OutputCollector()
        collector_token = turn_output_collector.set(collector)
        if resume_seed is not None and resume_seed.delivered_files:
            # The files an earlier attempt delivered before the
            # turn paused are already stored (pending); this attempt adopts
            # them with its reply and counts them against the turn's bounds.
            try:
                carried_files = await load_pending_delivered_files(
                    user_id=actor.id,
                    conversation_id=conv_id,
                    attachment_ids=list(resume_seed.delivered_files),
                )
                collector.carried = [(m.attachment_id, m.byte_size) for m in carried_files]
            except Exception:
                logger.exception("Failed to read the carried files of conversation %s", conv_id)
                # Still named by every checkpoint and adopted with the reply
                # (their sizes are unknown here, so they weigh nothing).
                collector.carried = [(i, 0) for i in resume_seed.delivered_files]
        status_cb_token = environment_status_cb.set(partial(_turn_send, websocket))
        daemons_token = turn_daemons_restarted.set(daemons_restarted)
        stop_token = turn_stop_requested.set(lambda: ctx.stop_requested)

        # The turn's heartbeat on its prompt, from a task of its
        # own (own short session per beat, never this turn's `db`), so a ↻
        # Retry from another device or tab is refused while this turn runs —
        # through model retry waits and the soft-limit pause alike. The
        # prompt is already claimed (stored with its first beat, or claimed
        # by `load_retry_target`). Stopped first thing in the `finally`
        # below, however the turn ends, and the attempt then marked ended.
        # A beat that finds the claim taken - the
        # turn was judged dead and put back on the queue while this process was
        # starved - supersedes this run: it stops at once (`lost_claim`), stores
        # no answer and dispatches nothing more; the run that holds the claim now
        # owns the prompt.
        lost_claim = [False]
        turn_task = asyncio.current_task()

        def _claim_lost() -> None:
            lost_claim[0] = True
            if turn_task is not None:
                turn_task.cancel()

        heartbeat = start_turn_heartbeat(user_message_id, claim[1], on_lost=_claim_lost)
        ctx.bind_prompt(user_message_id, claim[1], frame_turn_id)
        # The id this attempt's frames carry, on its prompt,
        # so a socket on another process can follow them.
        try:
            await set_turn_frame_id(user_message_id, claim[1], frame_turn_id)
        except Exception:
            logger.warning("Storing the turn's frame id failed", exc_info=True)

        # After every tool call - and before every
        # dispatched one, with the call marked in flight - the gathered set is
        # written to the prompt (own short session, encrypted), so a turn
        # killed by a crash or a deploy can be continued, never re-sending the
        # call that was in flight.
        async def _write_checkpoint() -> None:
            if gathered_turn.in_flight is not None:
                # A call began: whatever streamed before it was a tool round's
                # preamble, not the answer.
                streamed_text.clear()
            if claim is None:
                return
            state = resume_state_of(gathered_turn, dispatched_writes)
            if state is not None and collector.carried:
                # The files an earlier pause stored stay named by
                # every checkpoint until a reply adopts them.
                state = replace(state, delivered_files=tuple(i for i, _s in collector.carried))
            stored = resume_storable(state) if state is not None else None
            if stored is not None and not await write_turn_checkpoint(
                user_message_id, claim[1], actor.id, stored
            ):
                # The write is claim-guarded and matched nothing: superseded.
                # It runs before every dispatch, so nothing more is sent.
                lost_claim[0] = True
                raise asyncio.CancelledError

        gathered_turn.checkpoint_cb = _write_checkpoint
        # The turn's snapshot names the step this attempt runs, whatever started it (a
        # chained step, a resumed pause, a step reclaimed by another runner).
        ctx.note_chain_step(chain_step_index)
        if chain_step_index > 0 or retry_of is not None:
            # The prompt names the step it is on, for the writers outside this run (a Stop of
            # a paused step); a fresh step also starts from no checkpoint.
            try:
                await mark_chain_step(
                    user_message_id, claim[1], chain_step_index, clear_checkpoint=is_chain_step
                )
            except Exception:
                logger.warning("Marking the chain step failed", exc_info=True)

        def _tool_round() -> None:
            # A model response started a tool call: the text it streamed before
            # it (a long preamble) is that round's, never the answer a Stop keeps.
            streamed_text.clear()

        gathered_turn.tool_round_cb = _tool_round
        slot_acquired = False
        chain_next: _ChainContinue | None = None
        # Stop (the runner cancelled this task on the owner's
        # request) and the other cancel - the process shutting down.
        abandoned = False
        stopped_partial = ""
        stopped_message_id: UUID | None = None
        in_flight_message = CALL_LOST_RESULT

        start = time.monotonic()
        status = AuditStatus.ERROR
        reply_files: list[dict] = []
        # What the stored answer carries (None for a failed turn).
        suggested_prompt_out: str | None = None
        # The save-as chip the stored answer carries (None for a failed turn).
        save_as_out: dict[str, str] | None = None
        # The reveal box's items of the reply that ended the turn.
        reply_secrets_out: list = []
        reply_secrets_message_id: UUID | None = None
        assistant_message_id: UUID | None = None
        sup_result: SupervisorResult | None = None
        turn_usage_cost: UsageCost | None = None
        error_detail: str | None = None
        # The failed turn's tool calls were stored for a Continue.
        resume_stored = False
        # What the audit row says of a turn that paused.
        paused_summary: str | None = None
        audit_written = False
        # A denial raises before `sup_result` exists, so the
        # finally's audit write below has nothing to read `.persona_name`/
        # `.skill_name` from. Captured here from the exception itself —
        # server-side only, never threaded into the WS `error` frame, the
        # persisted assistant message, or any trace payload.
        denied_persona_name: str | None = None
        denied_skill_name: str | None = None

        try:
            # Wait here, status `queued`, until the
            # process has a free slot and the user is under their limit.
            if not is_chain_step:
                ctx.begin_step()
            if is_chain_step:
                # The turn already holds its slot; the client opens the next bubble.
                slot_acquired = True
                await _turn_send(
                    websocket,
                    {
                        "type": "chain_step",
                        "step": chain_step_index,
                        "user_message_id": str(user_message_id),
                    },
                )
            else:
                await ctx.acquire_slot(await get_user_running_turns_limit())
                slot_acquired = True
            try:
                await set_turn_status(user_message_id, claim[1], TurnStatus.RUNNING)
            except Exception:
                logger.warning("Setting the turn status failed", exc_info=True)
            if resumed_attempt:
                # A resumed or requeued attempt keeps the turn's id
                # but restarts its text and offsets at 0. Whoever follows the
                # turn (and the origin) drops what the earlier attempt streamed
                # before this one's first chunk.
                await _reset("resumed", "same")
            sup_result = await _finishing(
                ctx,
                Supervisor().run(
                    user_id=actor.id,
                    audit_event_id=audit_event_id,
                    sequence=0,
                    message=effective_message,
                    message_history=history,
                    db=db,
                    attachments=binary_attachments or None,
                    attachment_refs=attachment_refs or None,
                    conversation_id=conv_id,
                    skill_id=skill_id,
                    detail_level=actor.detail_level,
                    resume=resume_seed,
                    prompt_id=user_message_id,
                    chain_cap=chain_cap,
                    chain=chain_run,
                    prompt_sequence=user_message_sequence,
                    # The soft tool-call limit's pause asks over this
                    # socket; without a reply registry (a direct call) nobody is
                    # asked and the soft limit is ignored.
                    # The question PAUSES the turn (it
                    # holds no task while it waits) - only a turn that can
                    # be handed back to the runner asks.
                    ask_to_continue=(
                        partial(_ask_to_continue, frame_turn_id) if ctx.can_pause else None
                    ),
                ),
            )
            if sup_result.chain_done:
                # The router decided no other persona is needed: this step has no answer.
                status = AuditStatus.SUCCESS
                if not is_chain_step:
                    # A Retry, Continue or resumed attempt of a step that failed: the failed
                    # reply would stay the latest and offer Retry forever. An empty reply of
                    # the step ends it (the thread shows no bubble for it).
                    await persist_assistant_message(
                        db,
                        conversation,
                        "",
                        audit_event_id=audit_event_id,
                        prompt_id=user_message_id,
                        chain_step=chain_step_index,
                    )
                raise _ChainEnded
            if sup_result.policy_blocked:
                status = AuditStatus.POLICY_BLOCKED
            elif sup_result.clarification_request is not None:
                status = AuditStatus.CLARIFICATION_REQUESTED
            else:
                status = AuditStatus.SUCCESS
            if await claim_superseded(user_message_id, claim[1]):
                lost_claim[0] = True
                raise asyncio.CancelledError  # superseded: the run holding the claim answers
            assistant_msg = await persist_assistant_message(
                db,
                conversation,
                sup_result.response,
                audit_event_id=audit_event_id,
                # The last suggest_next_prompt call's text, stored
                # encrypted with the answer (a failed turn stores no answer,
                # so it keeps none and its error frame carries none).
                suggested_prompt=collector.suggested_prompt,
                # The last suggest_save_as call, stored encrypted too.
                save_as_suggestion=collector.save_as_suggestion,
                # The questions the `ask_user` tool put to the
                # employee during the turn, with what they chose.
                user_choices=gathered_turn.choices,
                # An answer that ended on the model's output limit
                # is stored as it is, marked cut off.
                cut_off_reason=(
                    sup_result.cut_off.reason if sup_result.cut_off is not None else None
                ),
                # The run stubbed some earlier tool results.
                tool_results_compacted=gathered_turn.tool_results_compacted,
                prompt_id=user_message_id,
                chain_step=chain_step_index,
                chain_persona_id=(
                    sup_result.persona_id if chainable_turn and sup_result.persona_id else None
                ),
            )
            answer_stored = True
            # The secrets a built-in handler minted this turn (never
            # seen by the model) were stashed on the prompt the moment they were made; the
            # reply just stored adopted them. The frame carries ids and labels only.
            reply_secrets_out = (await message_secrets.read_public(db, assistant_msg, actor.id))[0]
            assistant_message_id = assistant_msg.id
            if retry_of is not None:
                # The prompt is answered - a failed attempt's
                # stored tool calls are no longer needed.
                try:
                    await clear_resume_state(db, conv_id, user_message_sequence)
                except Exception:
                    logger.exception("Failed to clear the stored tool calls of %s", conv_id)
            suggested_prompt_out = collector.suggested_prompt
            save_as_out = collector.save_as_suggestion
            if answers_clarification:
                await clear_pending_clarification(db, conversation)
            # Persist tool-returned images on the assistant message so they survive
            # reload / show in history. Same limits as the live display.
            tool_images = extract_tool_result_images(sup_result.tool_result)
            tool_raw_images: list[tuple[bytes, str]] = []
            for img in tool_images[:MAX_IMAGES_PER_MESSAGE]:
                if img["media_type"] not in ALLOWED_IMAGE_MEDIA_TYPES:
                    continue
                try:
                    raw = base64.b64decode(img["data"])
                except ValueError:
                    continue
                if len(raw) <= MAX_IMAGE_BYTES:
                    tool_raw_images.append((raw, img["media_type"]))
            if tool_raw_images:
                await persist_message_attachments(db, assistant_msg, tool_raw_images, actor.id)
            # The files the environment delivered with this
            # answer, stored as attachments of the reply (separate commit).
            if collector.files or collector.carried:
                reply_files = await _store_reply_files(
                    assistant_msg.id, actor.id, collector, conv_id
                )
            if (
                conversation.message_count == 2
                and conversation.title is None
                and not conversation.title_user_set
            ):
                asyncio.create_task(
                    _generate_title_background(
                        conv_id,
                        actor.id,
                        partial(_safe_send, websocket),
                        audit_event_id=audit_event_id,
                    )
                )
            if sup_result.clarification_request is not None:
                await set_pending_clarification(
                    db,
                    conversation,
                    original_message=message,
                    question=sup_result.clarification_request,
                )

        except _ChainEnded:
            pass

        except ProfileDeniedError as exc:
            # The user's own security profile refused a tool (or
            # the skill) — say so, naming nothing the user cannot reach.
            status = AuditStatus.RBAC_DENIED
            error_detail = PROFILE_DENIED_DETAIL
            denied_persona_name = exc.persona_name
            denied_skill_name = exc.skill_name
            _queue_turn_error("profile_denied", error_detail)

        except RBACDeniedError as exc:
            status = AuditStatus.RBAC_DENIED
            error_detail = "Access denied"
            # Admin-audit-only — see the field declarations above.
            denied_persona_name = exc.persona_name
            denied_skill_name = exc.skill_name
            _queue_turn_error("rbac_denied", error_detail)

        except UndeclaredToolError:
            # Without this clause the exception
            # fell through to the generic `except Exception` below — the
            # per-call `audit_tool_call_steps` row already correctly records
            # `undeclared_tool_denied` (written inside the chokepoint before
            # this propagates), but the user saw "An internal error
            # occurred" and the turn was logged at ERROR with a full
            # traceback for what is actually a clean, expected denial (an
            # admin narrowed the skill's declared tool set). Same shape as
            # That exception was once
            # defined twice (supervisor + groups/base) with only one class
            # caught here, so a skill-level denial fell through the same way
            # this clause exists to prevent for undeclared-tool denials.
            logger.info("Undeclared-tool denial for user %s", actor.id)
            error_detail = (
                "That action is no longer available for this skill. "
                "Ask your administrator to review the skill's configuration."
            )
            _queue_turn_error("undeclared_tool", error_detail)

        except PersonaSelectionRequiredError as exc:
            # Backstop: the pre-persist check above normally
            # refuses these turns; this catches a selection that dropped out
            # between that check and routing.
            error_detail = (
                PERSONA_REQUIRED_DROPPED_OUT_DETAIL
                if exc.had_selection
                else PERSONA_REQUIRED_NEVER_SELECTED_DETAIL
            )
            _queue_turn_error("persona_required", error_detail)

        except SkillNotInvocableError:
            # The invoked skill is not offered (enabled) by any
            # persona the conversation still selects.
            error_detail = SKILL_NOT_INVOCABLE_DETAIL
            _queue_turn_error("skill_not_invocable", error_detail)

        except AttachmentsUnreadableError as exc:
            # The answering persona's model (or, after it
            # failed, its backup) cannot read the attached file — there is
            # no Supervisor answer to fall back on any more.
            if exc.by_backup:
                code = "fallback_no_attachment_support"
                error_detail = FALLBACK_NO_ATTACHMENT_SUPPORT_DETAIL
            elif exc.document:
                code = "model_no_document_support"
                error_detail = "The current model doesn't support document input."
            else:
                code = "model_no_image_support"
                error_detail = "The current model doesn't support image input."
            _queue_turn_error(code, error_detail)

        except RouteSelectionError:
            logger.error("Supervisor routing failed for user %s", actor.id, exc_info=True)
            error_detail = "Could not route your request. Please try again."
            _queue_turn_error("routing_error", error_detail)

        except LLMTransientError as exc:
            if exc.error_kind != FAILURE_KIND_OUTPUT_RETRIES:
                # This kind's per-run WARNING (llm.py) is its one
                # measured line; no generic one on top of it.
                logger.warning("LLM transient error after retry for user %s: %s", actor.id, exc)
            if exc.error_kind == FAILURE_KIND_OUTPUT_LIMIT:
                # Every model of the list ran out of output room
                # (after one retry each) — its own retryable code, never
                # `llm_transient`'s "temporarily unavailable".
                error_detail = MODEL_OUTPUT_LIMIT_DETAIL
                _queue_turn_error("model_output_limit", error_detail)
            elif exc.error_kind == FAILURE_KIND_OUTPUT_RETRIES:
                # Every model of the list kept answering in a form
                # the call could not use - its own retryable code and a fixed
                # detail that never carries the model's text.
                error_detail = MODEL_OUTPUT_RETRIES_DETAIL
                _queue_turn_error("model_output_retries", error_detail)
            else:
                error_detail = llm_transient_detail(
                    exc.requested_wait_ms, exc.requested_wait_source
                )
                _queue_turn_error("llm_transient", error_detail)

        except ContentFilterError as exc:
            # The provider's content filter stopped
            # the answer — never regenerated (the same answer would be
            # refused again). Its own code, not retryable: re-sending the
            # same prompt hits the same filter; rephrasing is the remedy. Not
            # `invalid_input` (a malformed pre-turn request): a filter stop
            # can come from the model's output or a tool result, and admins
            # count them separately.
            logger.warning("Content filter stopped the answer for user %s: %s", actor.id, exc)
            error_detail = CONTENT_FILTERED_DETAIL
            _queue_turn_error("content_filtered", error_detail)

        except AnswerRegenerationFailedError as exc:
            # The answer dropped mid-stream, was reset and
            # regenerated once, and the regeneration failed too — no
            # second reset; the employee's ↻ Retry applies.
            logger.warning("Regenerated answer failed for user %s: %s", actor.id, exc)
            error_detail = ANSWER_INTERRUPTED_DETAIL
            _queue_turn_error("answer_interrupted", error_detail)

        except FallbackCannotReadAttachmentsError as exc:
            # The answering model failed and its backup cannot
            # read the attached file, so the backup was never sent it — say
            # so, instead of the provider error sending it would have caused.
            logger.warning("No readable fallback for user %s: %s", actor.id, exc)
            error_detail = FALLBACK_NO_ATTACHMENT_SUPPORT_DETAIL
            _queue_turn_error("fallback_no_attachment_support", error_detail)

        except NoSkillsConfiguredError:
            error_detail = (
                "That skill is not available right now. "
                "Ask your administrator to check that it is enabled."
            )
            _queue_turn_error("no_skills", error_detail)

        except OAuthTransientError as exc:
            error_detail = str(exc)
            _queue_turn_error("oauth_transient_error", error_detail)

        except OAuthConsentRequired as exc:
            # Same-session lookup: begin_consent takes the ORM row on this
            # turn's db (the oauth module owns the query).
            server = await get_server_for_consent(db, exc.mcp_server_id)
            if server is not None:
                try:
                    authorize_url, state = await begin_consent(
                        db=db,
                        user_id=actor.id,
                        server=server,
                        reason=exc.reason,
                        original_request_context={
                            "message_text": message,
                            "detailed_view": client_wants_trace,
                        },
                    )
                    closing_frames.append(
                        _pause_frame(
                            {
                                "type": "needs_consent",
                                "mcp_server_id": str(exc.mcp_server_id),
                                "mcp_server_name": exc.mcp_server_name,
                                "reason": exc.reason,
                                "authorize_url": authorize_url,
                                "state": state,
                            }
                        )
                    )
                    # needs_consent resolves via popup — no error to persist
                except Exception:
                    logger.exception(
                        "begin_consent failed for server %s user %s",
                        exc.mcp_server_id,
                        actor.id,
                    )
                    error_detail = "Failed to initiate OAuth connection"
                    _queue_turn_error("oauth_consent_error", error_detail)
            else:
                error_detail = "OAuth server not found"
                _queue_turn_error("oauth_server_not_found", error_detail)

        except CredentialRequired as exc:
            # The per-user static-credential counterpart to
            # OAuthConsentRequired above. No authorize-URL/popup step here:
            # the employee surfaces render a credential form in place of an
            # OAuth redirect (username+password for "basic", one field
            # otherwise), then retry the same way a successful OAuth popup
            # retries — see packages/chat-core's `needs_credential` handling.
            closing_frames.append(
                _pause_frame(
                    {
                        "type": "needs_credential",
                        "mcp_server_id": str(exc.mcp_server_id),
                        "mcp_server_name": exc.mcp_server_name,
                        "credential_scheme": exc.credential_scheme,
                    }
                )
            )
            # needs_credential resolves via the credential form — no error to persist

        except CredentialRefused as exc:
            # A per-user static server refused the employee's own
            # credential and the call was not retried. Same frame as any tool
            # error, but the detail says what happened, with no HTTP status
            # (standard view); `str(exc)`, logged here, is the safe detailed
            # refusal text with the status, never the upstream body.
            logger.warning("MCP credential refused for user %s: %s", actor.id, exc)
            error_detail = exc.employee_message
            _queue_turn_error("tool_error", error_detail)

        except (McpCallError, WrapperDispatchError) as exc:
            logger.warning("MCP tool-call error for user %s: %s", actor.id, exc)
            error_detail = (
                "The integration encountered an error and could not complete your request. "
                "If this continues, contact your administrator."
            )
            _queue_turn_error("tool_error", error_detail)

        except TurnPausedError as paused:
            # The turn PAUSES. Its checkpoint (the gathered
            # calls, the question's numbers, whether the soft limit was already
            # asked) is stored encrypted on the prompt, `turn_status` becomes
            # `paused`, the heartbeat stops and the task ENDS: nothing holds a
            # slot, a per-user count or a connection while it waits.
            await _recover_session(db)
            pause_ok = False
            # The files delivered since the last pause, stored at
            # this one (pending, encrypted) - the checkpoint carries only their ids.
            new_pending_ids: list[UUID] = []
            carried_ids = [i for i, _s in collector.carried]
            try:
                paused_state = resume_state_of(gathered_turn, dispatched_writes, allow_empty=True)
                if paused_state is None:
                    raise RuntimeError("the turn paused before choosing a persona")
                if collector.files:
                    stored_files = await store_pending_delivered_files(
                        user_id=actor.id,
                        conversation_id=conv_id,
                        files=[(f.data, f.media_type, f.name) for f in collector.files],
                    )
                    new_pending_ids = [m.attachment_id for m in stored_files]
                paused_state = replace(
                    paused_state, delivered_files=tuple(carried_ids + new_pending_ids)
                )
                pause_info = PauseInfo(
                    kind=paused.kind,
                    turn_id=frame_turn_id,
                    calls_made=paused.calls_made,
                    soft_limit=paused.soft_limit,
                    hard_limit=paused.hard_limit,
                    choice=paused.choice,
                    confirm=paused.confirm,
                )
                paused_state = replace(
                    paused_state,
                    calls_made=max(paused.calls_made, len(paused_state.calls)),
                    pause=pause_info,
                )
                paused_json = resume_storable(paused_state)
                if paused_json is None:
                    raise RuntimeError("the paused turn's state is too large to keep")
                await stop_turn_heartbeat(heartbeat)
                # Everything this task writes about the
                # attempt - its trace row and its audit row - is scheduled BEFORE
                # the pause is committed. Once it is, a Stop or an answer may
                # take the row at once, and its own (later) audit row must be the
                # conversation's latest attempt.
                paused_summary = f"Paused ({paused.kind})"
                write_trace_event(
                    audit_event_id,
                    TURN_PAUSED_TRACE_SEQUENCE,
                    TraceEventType.TURN_PAUSED,
                    "chat",
                    {
                        "reason": paused.kind,
                        "calls_made": paused.calls_made,
                        **(
                            {"soft_limit": paused.soft_limit, "hard_limit": paused.hard_limit}
                            if paused.kind == TurnWaitReason.TOOL_LIMIT.value
                            else {}
                        ),
                    },
                )
                status = AuditStatus.SUCCESS
                write_audit_event(
                    event_id=audit_event_id,
                    user_id=actor.id,
                    user_role=actor.role,
                    status=status,
                    conversation_id=conv_id,
                    response_summary=paused_summary,
                    latency_ms=int((time.monotonic() - start) * 1000),
                    supervisor_model_id=models_record.routing_id,
                    subagent_model_id=models_record.answer_id,
                )
                audit_written = True
                pause_ok = await pause_turn_attempt(
                    user_message_id,
                    claim[1],
                    actor.id,
                    paused_json,
                    TurnWaitReason(paused.kind),
                )
            except Exception:
                logger.exception("Pausing the turn of conversation %s failed", conv_id)
            if not pause_ok and new_pending_ids:
                # The turn ends as an error instead and stores the files it holds
                # in memory with that reply: the pending copies must not outlive it.
                try:
                    await delete_pending_delivered_files(
                        user_id=actor.id, attachment_ids=new_pending_ids
                    )
                except Exception:
                    logger.exception("Failed to drop the pending files of %s", conv_id)
            if pause_ok:
                paused_claim_token = claim[1]
                # A Stop that reached this turn between its run ending and the
                # pause being stored was refused then (the turn was finishing):
                # it stops the paused turn now.
                stopped_frames: list[dict] = []
                if ctx.stop_pending:
                    try:
                        stopped_frames = (
                            await stop_paused_turn(get_turn_runner(), actor, conv_id, publish=False)
                            or []
                        )
                    except Exception:
                        logger.exception("Stopping the just-paused turn of %s failed", conv_id)
                # Frames announcing the pause go out only while the row is still
                # that pause - not after a Stop or a newer attempt took it.
                still_paused = not stopped_frames and await is_still_paused(
                    user_message_id, paused_claim_token
                )
                if still_paused and paused.kind == TurnWaitReason.TOOL_LIMIT.value:
                    closing_frames.append(question_frame(paused_claim_token, pause_info))
                if still_paused and paused.kind == TurnWaitReason.USER_CHOICE.value:
                    prompt = choice_frame(paused_claim_token, pause_info)
                    if prompt is not None:
                        closing_frames.append(prompt)
                if still_paused and paused.kind == TurnWaitReason.TOOL_CONFIRM.value:
                    card = confirm_frame(paused_claim_token, pause_info)
                    if card is not None:
                        closing_frames.append(card)
                closing_frames.extend(stopped_frames)
                # The attempt is over (paused, not ended): the finally below
                # must not end it, and the runner frees the slot at once.
                claim = None
                ctx.pause(paused.kind, announce=still_paused)
            else:
                error_detail = PAUSE_UNAVAILABLE_DETAIL
                _queue_turn_error("internal_error", error_detail)

        except asyncio.CancelledError:
            if lost_claim[0]:
                # Superseded: neither a Stop nor a crash - no reply, no
                # end write, no audit row; the newer run owns the prompt.
                claim = None
                audit_written = True
                raise
            if not ctx.stop_requested:
                # Not a Stop: the process is shutting down. The attempt ENDS
                # (so Retry is offered at once) but keeps its checkpoint, so
                # Continue is offered too.
                abandoned = True
                raise
            # Stop. The cancel is consumed here; what Stop keeps
            # depends on where the turn was.
            task = asyncio.current_task()
            if task is not None:
                while task.cancelling():
                    task.uncancel()
            await _recover_session(db)
            stop_phase = (
                "queued"
                if not slot_acquired
                else "tools"
                if gathered_turn.in_flight is not None or not streamed_text
                else "writing"
            )
            stopped_partial = "".join(streamed_text) if stop_phase == "writing" else ""
            in_flight_message = CALL_STOPPED_RESULT
            write_trace_event(
                audit_event_id,
                TURN_STOPPED_TRACE_SEQUENCE,
                TraceEventType.TURN_STOPPED,
                "chat",
                {
                    "phase": stop_phase,
                    "calls": len(gathered_turn.calls),
                    **({"workspace_daemons_restarted": True} if daemons_restarted[0] else {}),
                },
            )
            if stop_phase == "writing":
                # The partial text is kept as the answer, marked stopped: the
                # note "You stopped this answer", Continue and Retry.
                status = AuditStatus.SUCCESS
                try:
                    conv = await load_conversation_owned_by(db, conv_id, actor.id)
                    if conv is None:
                        raise RuntimeError("conversation vanished")
                    stopped_message = await persist_assistant_message(
                        db,
                        conv,
                        stopped_partial,
                        audit_event_id=audit_event_id,
                        cut_off_reason=CutOffReason.STOPPED.value,
                        tool_results_compacted=gathered_turn.tool_results_compacted,
                        prompt_id=user_message_id,
                        chain_step=chain_step_index,
                        chain_persona_id=_step_persona(chain_run),
                    )
                    stopped_message_id = stopped_message.id
                    answer_stored = True
                    reply_secrets_out = (
                        await message_secrets.read_public(db, stopped_message, actor.id)
                    )[0]
                    reply_secrets_message_id = stopped_message.id
                    if retry_of is not None:
                        await clear_resume_state(db, conv_id, user_message_sequence)
                    if collector.files or collector.carried:
                        reply_files = await _store_reply_files(
                            stopped_message.id, actor.id, collector, conv_id
                        )
                except Exception:
                    logger.exception("Failed to store the stopped answer of %s", conv_id)
                    stopped_partial = ""
                    stopped_message_id = None
                    error_detail = TURN_STOPPED_DETAIL
                    _queue_turn_error("stopped", error_detail)
            else:
                # Between or during tool calls, or still queued: the turn ends
                # with its checkpoint (Continue resumes it), and Retry.
                error_detail = TURN_STOPPED_DETAIL
                _queue_turn_error("stopped", error_detail)

        except ModelHTTPError as exc:
            # A permanent provider refusal that survived the
            # backup walk (credits depleted, card required, bad key, unknown
            # model) — its own code, the employee told only that the provider
            # refused (the provider's text can carry account links; it is in
            # the `llm_refused` trace row and this log line). One WARNING, no
            # traceback. Any other provider error is an unexpected one.
            refusal = classify_model_refusal(exc)
            if refusal is None:
                logger.exception("Chat turn error for user %s", actor.id)
                error_detail = "An internal error occurred"
                _queue_turn_error("internal_error", error_detail)
            elif refusal.category is RefusalCategory.TOO_LONG:
                # The conversation outgrew the model's context window: not
                # retryable (the same conversation fails again).
                log_model_refusal(logger, f"Chat turn for user {actor.id}", exc, refusal)
                error_detail = CONTEXT_TOO_LONG_DETAIL
                _queue_turn_error("context_too_long", error_detail)
            else:
                log_model_refusal(logger, f"Chat turn for user {actor.id}", exc, refusal)
                error_detail = MODEL_REFUSED_DETAIL
                _queue_turn_error("model_refused", error_detail)

        except Exception:
            logger.exception("Chat turn error for user %s", actor.id)
            error_detail = "An internal error occurred"
            _queue_turn_error("internal_error", error_detail)

        finally:
            # The turn is over (answer, error, cancel, socket
            # close, a pause that timed out) — its heartbeat stops
            # first; the attempt is marked ended once its outcome is
            # recorded below (liveness never reads that outcome).
            await stop_turn_heartbeat(heartbeat)
            _local_dispatch_cb.reset(dispatch_cb_token)
            turn_session_owner.reset(owner_token)
            turn_output_collector.reset(collector_token)
            environment_status_cb.reset(status_cb_token)
            turn_daemons_restarted.reset(daemons_token)
            turn_stop_requested.reset(stop_token)
            turn_dispatched_writes.reset(writes_token)
            turn_gathered.reset(gathered_token)
            turn_models.reset(models_token)
            _text_chunk_cb.reset(chunk_cb_token)
            _stream_reset_cb.reset(reset_cb_token)
            if cb_token is not None:
                _trace_stream_cb.reset(cb_token)
            _progress_cb.reset(progress_token)

            if error_detail is not None and (
                claim is None or not await claim_superseded(user_message_id, claim[1])
            ):
                # Only scalars from here on: the rollback below
                # expires `conversation` and the caller's user row alike.
                try:
                    # Roll back any aborted/pending transaction before persisting.  The user
                    # message was already committed, and audit/trace writers use their own
                    # sessions, so this rollback is safe.
                    await db.rollback()
                    # Reload cleanly after rollback. load_conversation_owned_by is the
                    # pre-existing persistence helper; the ownership filter is a no-op
                    # here (this turn already loaded/created the conversation as owner).
                    conv = await load_conversation_owned_by(db, conv_id, actor.id)
                    if conv is not None:
                        # A retryable failure after tool calls keeps
                        # them (encrypted) on the error reply for a Continue.
                        # Building the record must never cost the error reply
                        # or the delivered files: on a failure there is simply
                        # no Continue.
                        resume_json: str | None = None
                        if (
                            turn_error_code is not None
                            and error_retryable(turn_error_code)
                            and not answer_stored
                        ):
                            try:
                                gathered_state = resume_state_of(
                                    gathered_turn,
                                    dispatched_writes,
                                    in_flight_message=in_flight_message,
                                )
                                if gathered_state is None and resume_seed is not None:
                                    # A resumed attempt that
                                    # ended before its run seeded the record (a Stop
                                    # while it was still queued, an early refusal)
                                    # hands its stored calls on unchanged - never
                                    # losing the Continue the prompt had.
                                    gathered_state = replace(
                                        resume_seed,
                                        pause=None,
                                        pause_answer=None,
                                        delivered_files=(),
                                    )
                                resume_json = (
                                    resume_storable(gathered_state)
                                    if gathered_state is not None
                                    else None
                                )
                            except Exception:
                                logger.exception(
                                    "Failed to build the resume state of conversation %s", conv_id
                                )
                                resume_json = None
                        try:
                            error_msg = await persist_assistant_message(
                                db,
                                conv,
                                error_detail,
                                audit_event_id=audit_event_id,
                                resume_state=resume_json,
                                prompt_id=user_message_id,
                                chain_step=chain_step_index,
                                chain_persona_id=_step_persona(chain_run),
                            )
                        except Exception:
                            if resume_json is None:
                                raise
                            # The record could not be encrypted or stored: the
                            # error reply is stored without it.
                            logger.exception(
                                "Failed to store the resume state of conversation %s", conv_id
                            )
                            resume_json = None
                            await db.rollback()
                            conv = await load_conversation_owned_by(db, conv_id, actor.id)
                            if conv is None:
                                raise
                            error_msg = await persist_assistant_message(
                                db,
                                conv,
                                error_detail,
                                audit_event_id=audit_event_id,
                                prompt_id=user_message_id,
                                chain_step=chain_step_index,
                                chain_persona_id=_step_persona(chain_run),
                            )
                        resume_stored = resume_json is not None
                        reply_secrets_out = (
                            await message_secrets.read_public(db, error_msg, actor.id)
                        )[0]
                        reply_secrets_message_id = error_msg.id
                        # Files the environment delivered before the turn
                        # failed are kept with the error reply: they already
                        # left the sandbox's /work/out.
                        if collector.files or collector.carried:
                            await _store_reply_files(error_msg.id, actor.id, collector, conv_id)
                except Exception:
                    logger.exception("Failed to persist error message for conversation %s", conv_id)

            latency_ms = int((time.monotonic() - start) * 1000)
            # The turn's cost snapshot, computed once from the
            # models' prices now - the `response` frame below shows it and the
            # audit row below stores it (in its INSERT), so they never differ.
            if sup_result is not None and sup_result.usage:
                try:
                    turn_usage_cost = await snapshot_of(db, sup_result.usage)
                except Exception:
                    logger.exception("Failed to price the usage of conversation %s", conv_id)
                    await _recover_session(db)
            # A turn that ended without a `SupervisorResult` (it failed,
            # or a Stop kept its partial text) still knows what it was doing - the
            # persona, skill, the tool it began last, the tokens spent so far - and
            # how it failed: its code, phase and exception type (never the text).
            failed: FailedTurnAudit | None = None
            if (
                sup_result is None
                and not audit_written
                and (turn_error_code is not None or stopped_message_id is not None)
            ):
                failed = await failed_turn_audit(
                    gathered_turn,
                    code=turn_error_code,
                    error_type=turn_error_type,
                    routed=models_record.routing_id is not None,
                )
            try:
                if audit_written:
                    raise _AuditAlreadyWritten
                write_audit_event(
                    event_id=audit_event_id,
                    user_id=actor.id,
                    user_role=actor.role,
                    status=status,
                    conversation_id=conv_id,
                    # On a denial `sup_result` is None but the
                    # RBACDeniedError may carry the denied group/skill name
                    # (captured above) — fall back to it so the admin-facing
                    # audit row is populated even though the turn produced
                    # no SupervisorResult. `denied_*` stay None on every
                    # non-denial path (initialised above), so this is a
                    # no-op there.
                    skill_group=(
                        sup_result.persona_name
                        if sup_result is not None
                        else denied_persona_name or (failed.skill_group if failed else None)
                    ),
                    skill_name=(
                        sup_result.skill_name
                        if sup_result is not None
                        else denied_skill_name or (failed.skill_name if failed else None)
                    ),
                    mcp_server=(
                        sup_result.mcp_server_name
                        if sup_result
                        else (failed.mcp_server if failed else None)
                    ),
                    mcp_server_id=(
                        sup_result.mcp_server_id
                        if sup_result
                        else (failed.mcp_server_id if failed else None)
                    ),
                    mcp_tool=(
                        sup_result.mcp_tool if sup_result else (failed.mcp_tool if failed else None)
                    ),
                    arguments=(
                        sup_result.arguments
                        if sup_result
                        else (failed.arguments if failed else None)
                    ),
                    supervisor_model_id=models_record.routing_id,
                    subagent_model_id=models_record.answer_id,
                    error_code=failed.error_code if failed else None,
                    error_phase=failed.error_phase if failed else None,
                    error_type=failed.error_type if failed else None,
                    response_summary=(
                        sup_result.response[:500]
                        if sup_result
                        else (stopped_partial[:500] or error_detail or paused_summary)
                    ),
                    latency_ms=latency_ms,
                    token_usage=(
                        sup_result.usage if sup_result else (failed.token_usage if failed else None)
                    ),
                    dispatch_via=(
                        sup_result.dispatch_via
                        if sup_result
                        else (failed.dispatch_via if failed else None)
                    ),
                    usage_cost=turn_usage_cost,
                )
            except _AuditAlreadyWritten:
                pass
            except Exception:
                logger.exception("Failed to write audit event for conversation %s", conv_id)

            # Ended only now that the error
            # reply is stored and the audit row scheduled, so the read never
            # shows a bare "No answer was received" for an attempt whose
            # reply is a moment away. An exit before this line (a raise in
            # the persistence above) is ended by the outer `finally`.
            if claim is not None:
                ended, claim = claim, None
                if (
                    sup_result is not None
                    and sup_result.chain_more
                    and answer_stored
                    and error_detail is None
                    and not abandoned
                    and not lost_claim[0]
                ):
                    # Another persona may answer next: the prompt stays claimed (no other
                    # attempt can start between the steps); `_process_turn` runs the next.
                    chain_next = _ChainContinue(conv_id, *ended)
                    try:
                        # The step before leaves no calls behind for the next one to replay,
                        # and the prompt names the step that starts next.
                        await mark_chain_step(
                            ended[0], ended[1], chain_step_index + 1, clear_checkpoint=True
                        )
                    except Exception:
                        logger.warning("Marking the next chain step failed", exc_info=True)
                elif abandoned and ctx.hands_back:
                    # A turn a runner claimed from the queue,
                    # cancelled because the runner is shutting down, goes back on
                    # the queue with its checkpoint (not counted as a death) for
                    # another runner to continue.
                    await _hand_back_and_announce(actor.id, conv_id, *ended)
                else:
                    # An abandoned turn (the process is shutting down) keeps its
                    # checkpoint: Continue is offered at once, from it.
                    await end_turn_attempt(*ended, keep_checkpoint=abandoned)

        # How the turn ended, for the user channel's closing
        # `conversation_activity` frame (a pause is the runner's own word).
        if ctx.paused_reason is None:
            ctx.set_outcome(
                ConversationActivity.STOPPED
                if stopped_message_id is not None or turn_error_code == "stopped"
                else ConversationActivity.FAILED
                if error_detail is not None
                else ConversationActivity.READY
            )

        # --- the queued closing frame(s), now that the turn is recorded -----------
        for frame in closing_frames:
            if frame.get("type") == "error" and resume_stored:
                # Only a turn whose tool calls are stored offers
                # Continue; every other error frame omits the field (false).
                frame["can_continue"] = True
            if frame.get("type") == "error" and reply_secrets_out:
                # The secrets minted before the turn failed are in the box
                # under the error reply.
                frame["secrets"] = [s.model_dump(mode="json") for s in reply_secrets_out]
                frame["message_id"] = str(reply_secrets_message_id)
            await _turn_send(websocket, frame)

        # --- the answer the user stopped ------------------------------
        if stopped_message_id is not None:
            await _turn_send(
                websocket,
                {
                    "type": "response",
                    "content": stopped_partial,
                    "clarification": False,
                    "files": reply_files,
                    "skills_changed": collector.skills_changed,
                    "suggested_prompt": None,
                    "secrets": [s.model_dump(mode="json") for s in reply_secrets_out],
                    "message_id": str(stopped_message_id),
                    "cut_off": True,
                    "cut_off_reason": CutOffReason.STOPPED.value,
                    "tool_results_compacted": gathered_turn.tool_results_compacted,
                    "workspace_daemons_restarted": daemons_restarted[0],
                    "user_message_id": str(user_message_id),
                    "wrote_tools": dispatched_writes.labels,
                },
            )

        # --- the router decided no other persona is needed ---------------------------
        if sup_result is not None and sup_result.chain_done:
            await _turn_send(websocket, {"type": "chain_done"})

        # --- send response -------------------------------------------------------
        if sup_result is not None and not sup_result.chain_done:
            # Render tool-returned images (display-only): emit one tool_image
            # frame per image BEFORE the response frame so the client attaches them to the
            # still-active turn. Limits mirror the image-attachment caps.
            if sup_result.tool_result is not None:
                images = extract_tool_result_images(sup_result.tool_result)
                for img in images[:MAX_IMAGES_PER_MESSAGE]:
                    if img["media_type"] not in ALLOWED_IMAGE_MEDIA_TYPES:
                        continue
                    # base64 expands ~4/3; approx decoded size without decoding the blob.
                    approx_bytes = (len(img["data"]) * 3) // 4
                    if approx_bytes > MAX_IMAGE_BYTES:
                        logger.warning("Skipping oversize tool image (~%d bytes)", approx_bytes)
                        continue
                    await _turn_send(
                        websocket,
                        {
                            "type": "tool_image",
                            "data": img["data"],
                            "media_type": img["media_type"],
                        },
                    )
            await _turn_send(
                websocket,
                {
                    "type": "response",
                    "content": sup_result.response,
                    "clarification": sup_result.clarification_request is not None,
                    "files": reply_files,
                    "skills_changed": collector.skills_changed,
                    "suggested_prompt": suggested_prompt_out,
                    "save_as_suggestion": save_as_out,
                    "user_choices": [choice_card(c) for c in gathered_turn.choices],
                    # The reveal box's items - ids and labels only,
                    # never a value (Reveal fetches it from an owner-only route).
                    "secrets": [s.model_dump(mode="json") for s in reply_secrets_out],
                    # The stored answer's id (what a Continue names
                    # in `continue_of`) and whether it ended on the output limit.
                    "message_id": (
                        str(assistant_message_id) if assistant_message_id is not None else None
                    ),
                    "cut_off": sup_result.cut_off is not None,
                    "cut_off_reason": (
                        sup_result.cut_off.reason if sup_result.cut_off is not None else None
                    ),
                    # The quiet "earlier tool results were compacted" line.
                    "tool_results_compacted": gathered_turn.tool_results_compacted,
                    # What ↻ Retry of a cut-off answer needs.
                    "user_message_id": str(user_message_id),
                    "wrote_tools": dispatched_writes.labels,
                    # The tokens and estimated cost, only for a
                    # user whose setting (or DEBUG grant) allows them - the
                    # key is absent otherwise, so nothing reaches the client.
                    **_usage_field(sup_result.usage, turn_usage_cost, actor),
                },
            )

        logger.debug("WS turn complete for user=%s", actor.email)
        return chain_next

    finally:
        try:
            # Claimed, but no turn ran (a refusal or a failure
            # between the claim and the heartbeat) — end the attempt.
            if claim is not None:
                task = asyncio.current_task()
                if (
                    ctx.hands_back
                    and not ctx.stop_requested
                    and task is not None
                    and task.cancelling()
                ):
                    # A shutdown cancel before the turn's main block: back to the queue
                    # with the checkpoint it holds (a paused kind's included), never
                    # ended.
                    await _hand_back_and_announce(
                        actor.id, locals().get("conv_id"), claim[0], claim[1]
                    )
                else:
                    await end_turn_attempt(*claim)
        finally:
            if dbg_token is not None:
                debug_mode_ctx.reset(dbg_token)
            request_id_ctx.reset(_rid_token)


async def run_claimed_turn(claimed: ClaimedTurn, ctx: TurnContext) -> None:
    """Run one attempt a chat runner claimed from the queue: the RUNNER's half of a turn. The
    receiving process stored the
    prompt (and its files) and queued the attempt; this reloads it - text, files
    and checkpoint, like a Retry or Continue does - and runs the engine for the
    user the row belongs to, with no socket: the frames go out over the bus to
    whoever watches the conversation.

    A user who is gone or deactivated since the prompt was queued gets no turn:
    the attempt is ended (the prompt stays unanswered, Retry is theirs to try if
    they come back)."""
    request = claimed.request
    run: dict[str, Any] = {
        "message_id": str(claimed.message_id),
        "claim": str(claimed.claim),
        "kind": request.get("kind") or "prompt",
        "answer": request.get("answer"),
    }
    data: dict[str, Any] = {
        "message": "",
        "conversation_id": str(claimed.conversation_id),
        "run_queued": run,
        "detailed_view": bool(request.get("detailed_view")),
        "debug": bool(request.get("debug")),
        "skill_id": request.get("skill_id"),
        "client_turn_id": request.get("client_turn_id"),
        "continued": bool(request.get("continued")),
    }
    if request.get("continue_of"):
        data["continue_of"] = request["continue_of"]
    if claimed.frame_id:
        # An attempt put back keeps the frame id its first attempt's frames carried.
        data["paused_turn_id"] = claimed.frame_id
    async with session() as db:
        user_row = await load_active_user(db, claimed.user_id)
        if user_row is None:
            logger.warning(
                "Chat turn %s of conversation %s: its user is gone or inactive - ended",
                claimed.message_id,
                claimed.conversation_id,
            )
            await end_turn_attempt(claimed.message_id, claimed.claim, keep_checkpoint=True)
            return
        # `db` already holds its transaction (the load above), so this adds no connection.
        await _process_turn(
            ctx.sink, user_row, db, data, None, ctx=ctx, actor=await Actor.for_user(db, user_row)
        )
    # Session closed; the runner is done with the turn.
    if ctx.paused_reason == "desktop":
        # The desktop may have connected while this turn was pausing for it.
        await resume_if_desktop_arrived(runner=get_turn_runner(), user_id=claimed.user_id)


def _retry_refusal_frame(resuming: bool) -> dict:
    """The `error` frame for a `retry_of` / `resume_of` naming a prompt that
    may not be re-run / continued: nothing was stored or called."""
    if resuming:
        return _error_frame("resume_not_allowed", RESUME_NOT_ALLOWED_DETAIL)
    return _error_frame("retry_not_allowed", RETRY_NOT_ALLOWED_DETAIL)


def _continue_error(exc: Exception) -> tuple[str, str] | None:
    """The `error` frame (code, detail) a failed Continue turn ends with
    or ``None`` for a client that went away. Mirrors the chat
     turn's mapping for the failures a tools-free model call can raise; nothing
     is stored for a failed Continue — the answer stays cut off, and Continue
     stays offered."""
    if isinstance(exc, WebSocketDisconnect):
        return None
    if isinstance(exc, ProfileDeniedError):
        return "profile_denied", PROFILE_DENIED_DETAIL
    if isinstance(exc, RBACDeniedError):
        return "rbac_denied", "Access denied"
    if isinstance(exc, NoSkillsConfiguredError):
        return "no_skills", (
            "That skill is not available right now. "
            "Ask your administrator to check that it is enabled."
        )
    if isinstance(exc, LLMTransientError):
        if exc.error_kind == FAILURE_KIND_OUTPUT_LIMIT:
            return "model_output_limit", MODEL_OUTPUT_LIMIT_DETAIL
        if exc.error_kind == FAILURE_KIND_OUTPUT_RETRIES:
            return "model_output_retries", MODEL_OUTPUT_RETRIES_DETAIL
        return "llm_transient", llm_transient_detail(
            exc.requested_wait_ms, exc.requested_wait_source
        )
    if isinstance(exc, ContentFilterError):
        return "content_filtered", CONTENT_FILTERED_DETAIL
    if isinstance(exc, AnswerRegenerationFailedError):
        return "answer_interrupted", ANSWER_INTERRUPTED_DETAIL
    if isinstance(exc, ModelHTTPError):
        refusal = classify_model_refusal(exc)
        if refusal is not None:
            log_model_refusal(logger, "Continue turn", exc, refusal)
            if refusal.category is RefusalCategory.TOO_LONG:
                return "context_too_long", CONTEXT_TOO_LONG_DETAIL
            return "model_refused", MODEL_REFUSED_DETAIL
    logger.error("Continue turn error", exc_info=exc)
    return "internal_error", "An internal error occurred"


async def _store_paused_resume_failure(
    db: "AsyncSession", actor: Actor, conversation_id: UUID, user_message_id: UUID
) -> None:
    """A paused turn whose resume failed: store the reason as an error reply
    with its `turn_error` and audit rows, so a reload
    shows it with Retry. Best effort - the error frame is sent regardless."""
    audit_id = uuid4()
    try:
        await db.rollback()
        conv = await load_conversation_owned_by(db, conversation_id, actor.id)
        if conv is None:
            return
        await persist_assistant_message(
            db, conv, PAUSE_UNAVAILABLE_DETAIL, audit_event_id=audit_id, prompt_id=user_message_id
        )
        write_trace_event(
            audit_id,
            TURN_ERROR_TRACE_SEQUENCE,
            TraceEventType.TURN_ERROR,
            "chat",
            {"code": "paused_resume_failed"},
        )
        write_audit_event(
            event_id=audit_id,
            user_id=actor.id,
            user_role=actor.role,
            status=AuditStatus.ERROR,
            conversation_id=conversation_id,
            response_summary=PAUSE_UNAVAILABLE_DETAIL,
            latency_ms=0,
        )
    except Exception:
        logger.exception("Failed to store the failed resume of %s", user_message_id)


async def _process_continue(
    websocket: WebSocket,
    actor: Actor,
    db: "AsyncSession",
    data: dict,
    *,
    ctx: TurnContext,
    intake: TurnIntake | None = None,
) -> None:
    """Finish a cut-off answer — a `continue_of` frame.

    Like any turn it goes through the runner queue. With *intake* this
    validates, claims the answer's prompt row for the attempt (the row the queue
    and the heartbeat live on - a Continue has no prompt of its own) and queues
    it; a frame with ``run_queued`` (built by ``run_claimed_turn``) is the
    runner's half, which does the model call and ends the attempt.

    it is a turn of the runner like any other (a queue slot, Stop
    from any watcher). A Stop that has written part of the continuation keeps
    it: appended to the same answer, marked ``stopped`` (Continue again, or
    Retry); a Stop before any text changes nothing.

    ``continue_of`` names the conversation's LATEST message, an assistant
    answer still marked ``cut_off`` (anything else is refused with a
    ``continue_not_allowed`` error frame, nothing stored or called). The turn
    runs as the persona (and invoked skill) that wrote the answer, read back
    from that answer's own ``group_routed`` trace row; it must still be in the
    conversation's live selection. One tools-free model call
    (``PersonaSubagent.continue_answer``) streams the continuation as
    ``text_chunk`` frames; it is appended to the SAME stored assistant message
    (re-encrypted whole) and the closing ``response`` frame carries the whole
    combined text, ``message_id`` and ``cut_off`` (false once it ended
    normally, true when cut off again). A failed Continue sends an ``error``
    frame and changes nothing: no error message is stored, no ``turn_error``
    row is written (the prompt's ↻ Retry decision is untouched). The turn
    writes its own audit row like any turn, and re-writes the original
    ``group_routed`` row so a later ↻ Retry still finds the invoked skill."""
    try:
        continue_of = UUID(str(data.get("continue_of")))
    except (ValueError, AttributeError, TypeError):
        await _safe_send(websocket, _error_frame("invalid_input", "Invalid continue_of"))
        return
    conversation_id_raw = data.get("conversation_id")
    try:
        conversation_id = UUID(str(conversation_id_raw)) if conversation_id_raw else None
    except (ValueError, AttributeError):
        await _safe_send(websocket, _error_frame("invalid_input", "Invalid conversation_id"))
        return
    if conversation_id is None:
        await _safe_send(
            websocket, _error_frame("continue_not_allowed", CONTINUE_NOT_ALLOWED_DETAIL)
        )
        return
    raw_turn_id = data.get("client_turn_id")
    if isinstance(data.get("run_queued"), dict) and isinstance(data.get("paused_turn_id"), str):
        raw_turn_id = data["paused_turn_id"]
    client_turn_id: str | None = (
        raw_turn_id
        if isinstance(raw_turn_id, str) and _CLIENT_TURN_ID_RE.fullmatch(raw_turn_id)
        else None
    )
    client_wants_trace = bool(data.get("detailed_view", False))
    # The attempt a runner claimed: the answer's prompt and the claim.
    queued_prompt: UUID | None = None
    queued_claim: UUID | None = None
    if isinstance(data.get("run_queued"), dict):
        queued_prompt = _uuid_or_none(data["run_queued"].get("message_id"))
        queued_claim = _uuid_or_none(data["run_queued"].get("claim"))
        if queued_prompt is None or queued_claim is None:
            await _safe_send(websocket, _error_frame("invalid_input", "Invalid run_queued"))
            return

    conversation = await load_conversation_owned_by(db, conversation_id, actor.id)
    if conversation is None:
        await _safe_send(websocket, _error_frame("not_found", "Conversation not found"))
        return
    conv_id = conversation.id
    ctx.bind_conversation(conv_id)
    try:
        message, cut_text = await load_continue_target(db, conv_id, actor.id, continue_of)
    except ContinueNotAllowed as exc:
        logger.info("continue_of %s refused for user %s: %s", continue_of, actor.id, exc)
        await _safe_send(
            websocket, _error_frame("continue_not_allowed", CONTINUE_NOT_ALLOWED_DETAIL)
        )
        return
    # Read before the first commit expires the row: scalars only from here on.
    message_id = message.id
    # The answer's FIRST audit row - what this Continue's own row
    # points at, so the answer's usage sums the first turn and every Continue.
    base_audit_id: UUID | None = message.audit_event_id
    routed = await answer_routing_payload(db, message)
    live = await _supervisor.live_selection(db, conv_id, actor.id)
    wanted = _routed_uuid(routed, "persona_id")
    persona = next((p for p in live if p.id == wanted), None) if wanted else None
    if persona is None and wanted is None and live:
        persona = live[0]  # an answer with no routing row: the first live persona
    if persona is None:
        state = await selection_state(db, actor.id, conv_id)
        if state == "never_selected":
            detail = (
                PERSONA_REQUIRED_MONITORING_DETAIL
                if await is_monitoring_conversation(db, conv_id)
                else PERSONA_REQUIRED_NEVER_SELECTED_DETAIL
            )
        else:
            detail = PERSONA_REQUIRED_DROPPED_OUT_DETAIL
        await _safe_send(websocket, _error_frame("persona_required", detail))
        return
    persona_id, persona_name = persona.id, persona.name
    skill_id = _routed_uuid(routed, "skill_id")
    # The conversation as stored: its last entry is the cut-off answer itself.
    history = await load_history_for_llm(db, conv_id, actor.id)
    # The prompt's own files, re-attached to the Continue call when the model
    # reads them (as ↻ Retry re-reads them): the model carries on from the same
    # documents the first attempt saw.
    try:
        prompt_files = await load_continue_files(db, conv_id, actor.id, message)
    except ContinueNotAllowed as exc:
        logger.info("continue_of %s refused for user %s: %s", continue_of, actor.id, exc)
        await _safe_send(
            websocket, _error_frame("continue_not_allowed", CONTINUE_NOT_ALLOWED_DETAIL)
        )
        return
    # End the read transaction (and the row lock the load took): the model call
    # below can run for a long time; the append locks the row again.
    await db.commit()

    # --- queue it (intake) / verify the claim (runner) -------------------
    if intake is not None:
        try:
            claimed_prompt = await claim_answer_prompt(db, conv_id, actor.id, message_id)
        except ConversationTurnInProgressError:
            await _safe_send(websocket, _error_frame("turn_in_progress", TURN_IN_PROGRESS_DETAIL))
            return
        if claimed_prompt is None:
            await _safe_send(
                websocket, _error_frame("continue_not_allowed", CONTINUE_NOT_ALLOWED_DETAIL)
            )
            return
        request = {
            "kind": "continue_answer",
            "detailed_view": client_wants_trace,
            "debug": data.get("debug") is True,
            "skill_id": None,
            "client_turn_id": client_turn_id,
            "answer": None,
            "continue_of": str(message_id),
        }
        if not await _queue_attempt(intake, actor, conv_id, *claimed_prompt, request):
            await end_turn_attempt(*claimed_prompt)
            await _safe_send(
                websocket,
                _error_frame(
                    "internal_error", "Your request could not be queued. Please try again."
                ),
            )
        return

    audit_event_id = uuid4()
    frame_turn_id = client_turn_id or str(audit_event_id)
    # The heartbeat of the prompt row this Continue runs on.
    continue_claim: tuple[UUID, UUID] | None = None
    continue_heartbeat = None
    continue_abandoned = False
    continue_lost = False
    if queued_prompt is not None and queued_claim is not None:
        if not await holds_claim(queued_prompt, queued_claim):
            return  # taken by another attempt: nothing to do, nothing to end
        continue_claim = (queued_prompt, queued_claim)
        continue_task = asyncio.current_task()

        def _continue_claim_lost() -> None:
            nonlocal continue_lost
            continue_lost = True
            if continue_task is not None:
                continue_task.cancel()

        continue_heartbeat = start_turn_heartbeat(
            queued_prompt, queued_claim, on_lost=_continue_claim_lost
        )
        ctx.bind_prompt(queued_prompt, queued_claim, frame_turn_id)
        try:
            await set_turn_frame_id(queued_prompt, queued_claim, frame_turn_id)
        except Exception:
            logger.warning("Storing the turn's frame id failed", exc_info=True)
    rid_token = request_id_ctx.set(str(uuid4()))
    dbg_token = None
    if debug_payloads_allowed(actor, requested=data.get("debug") is True):
        dbg_token = debug_mode_ctx.set(True)
    stream_trace = _should_stream(await get_detailed_view_mode(), client_wants_trace)
    should_stream_trace = stream_trace or dbg_token is not None
    cb_token = _trace_stream_cb.set(
        partial(_send_trace_frame, websocket, should_stream_trace, turn_id=frame_turn_id)
    )
    progress = _ProgressSender(websocket, frame_turn_id)
    progress_token = _progress_cb.set(progress)
    continued_text: list[str] = []
    continued_chars = 0

    async def _chunk(content: str) -> None:
        nonlocal continued_chars
        offset = continued_chars
        continued_chars += len(content)
        await _send_chunk_frame(websocket, frame_turn_id, content, offset)
        progress.reset()
        continued_text.append(content)

    async def _reset(reason: str, model: str) -> None:
        nonlocal continued_chars
        await _send_stream_reset_frame(websocket, frame_turn_id, reason, model)
        progress.reset()
        continued_text.clear()
        continued_chars = 0

    chunk_cb_token = _text_chunk_cb.set(_chunk)
    reset_cb_token = _stream_reset_cb.set(_reset)
    # The model that wrote the continuation, for its audit row.
    continue_models = TurnModels()
    continue_models_token = turn_models.set(continue_models)
    stopped_reason: str | None = None
    slot_acquired = False
    usage_acc: list[dict] = []
    continue_error_type: str | None = None
    start = time.monotonic()
    status = AuditStatus.ERROR
    combined: str | None = None
    still_cut_off: CutOff | None = None
    continuation = ""
    error: tuple[str, str] | None = None
    try:
        seq = 0
        # Marks this audit id as a Continue's, not an attempt of the prompt
        # (`retry_eligibility` leaves it out).
        write_trace_event(
            audit_event_id,
            seq,
            TraceEventType.ANSWER_CONTINUED,
            "supervisor",
            {"message_id": str(message_id)},
        )
        seq += 1
        if routed is not None:
            # The original routing row again: the badge is unchanged, and a
            # ↻ Retry after this turn still reads the invoked skill from the
            # latest attempt's trail.
            write_trace_event(
                audit_event_id, seq, TraceEventType.GROUP_ROUTED, "supervisor", routed
            )
            seq += 1
        try:
            await ctx.acquire_slot(await get_user_running_turns_limit())
            slot_acquired = True
            if queued_claim is not None and isinstance(data.get("paused_turn_id"), str):
                # A Continue put back on the queue streams from offset
                # 0 again under the same turn id (the client returns to the base).
                await _reset("resumed", "same")
            continued = await _finishing(
                ctx,
                PersonaSubagent(persona_id, skill_id, actor.detail_level).continue_answer(
                    user_id=actor.id,
                    audit_event_id=audit_event_id,
                    sequence=seq,
                    db=db,
                    message_history=history,
                    attachments=[
                        BinaryContent(data=raw, media_type=mt) for raw, mt, _fn in prompt_files
                    ]
                    or None,
                    usage_out=usage_acc,
                ),
            )
            continuation = continued.text
            still_cut_off = continued.cut_off
            if continue_claim is not None and await claim_superseded(*continue_claim):
                continue_lost = True  # superseded: store nothing
                raise asyncio.CancelledError
            # The load locked the row; the model call ran with the session
            # released for any retry wait, so re-read it before appending.
            fresh, current_text = await load_continue_target(db, conv_id, actor.id, message_id)
            if current_text != cut_text:
                # A concurrent Continue appended while this one ran: appending
                # a second continuation would repeat text.
                raise ContinueNotAllowed("the answer changed while it was continued")
            combined = await append_to_assistant_message(
                db,
                fresh,
                user_id=actor.id,
                current_text=current_text,
                continuation=continuation,
                cut_off_reason=still_cut_off.reason if still_cut_off is not None else None,
            )
            status = AuditStatus.SUCCESS
        except asyncio.CancelledError:
            if not ctx.stop_requested:
                continue_abandoned = not continue_lost
                raise
            task = asyncio.current_task()
            if task is not None:
                while task.cancelling():
                    task.uncancel()
            await _recover_session(db)
            continuation = "".join(continued_text)
            write_trace_event(
                audit_event_id,
                TURN_STOPPED_TRACE_SEQUENCE,
                TraceEventType.TURN_STOPPED,
                "chat",
                {"phase": "queued" if not slot_acquired else "writing", "calls": 0},
            )
            error = ("stopped", TURN_STOPPED_DETAIL)
            if continuation:
                try:
                    fresh, current_text = await load_continue_target(
                        db, conv_id, actor.id, message_id
                    )
                    if current_text != cut_text:
                        raise ContinueNotAllowed("the answer changed while it was continued")
                    combined = await append_to_assistant_message(
                        db,
                        fresh,
                        user_id=actor.id,
                        current_text=current_text,
                        continuation=continuation,
                        cut_off_reason=CutOffReason.STOPPED.value,
                    )
                    stopped_reason = CutOffReason.STOPPED.value
                    status = AuditStatus.SUCCESS
                    error = None
                except Exception:
                    logger.exception("Failed to store the stopped continuation of %s", conv_id)
                    await _recover_session(db)
        except ContinueNotAllowed:
            # Another tab finished (or replaced) the answer while this one ran.
            await db.rollback()
            error = ("continue_not_allowed", CONTINUE_NOT_ALLOWED_DETAIL)
        except Exception as exc:
            if isinstance(exc, (RBACDeniedError, ProfileDeniedError)):
                status = AuditStatus.RBAC_DENIED
            await db.rollback()
            error = _continue_error(exc)
            continue_error_type = type(exc).__name__
    finally:
        turn_models.reset(continue_models_token)
        _text_chunk_cb.reset(chunk_cb_token)
        _stream_reset_cb.reset(reset_cb_token)
        _trace_stream_cb.reset(cb_token)
        _progress_cb.reset(progress_token)
        if continue_heartbeat is not None:
            await stop_turn_heartbeat(continue_heartbeat)
        # This Continue's usage, priced once - the frame shows it
        # merged into the answer's so far, the row stores it (and points at the
        # answer's first row). `continued_usage` is read BEFORE the row is
        # written, so it never counts this Continue twice.
        continue_token_usage = _aggregate_usage(usage_acc)
        continue_cost = None
        continued_usage: dict | None = None
        if continue_token_usage:
            try:
                async with session() as usage_db:
                    continue_cost = await snapshot_of(usage_db, continue_token_usage)
            except Exception:
                logger.exception("Failed to price the usage of a Continue in %s", conv_id)
        if base_audit_id is not None and visibility_of(actor).any:
            try:
                async with session() as usage_db:
                    continued_usage = (
                        await answer_usages(
                            usage_db, [base_audit_id], actor.id, visibility_of(actor)
                        )
                    ).get(base_audit_id)
            except Exception:
                logger.exception("Failed to read the usage of the answer %s continues", message_id)
        try:
            write_audit_event(
                event_id=audit_event_id,
                user_id=actor.id,
                user_role=actor.role,
                status=status,
                conversation_id=conv_id,
                skill_group=persona_name,
                skill_name=None,
                mcp_server=None,
                mcp_server_id=None,
                mcp_tool=None,
                arguments=None,
                response_summary=continuation[:500] if combined is not None else "continue failed",
                latency_ms=int((time.monotonic() - start) * 1000),
                token_usage=continue_token_usage,
                dispatch_via=None,
                usage_cost=continue_cost,
                continues_audit_event_id=base_audit_id,
                subagent_model_id=continue_models.answer_id,
                error_code=error[0] if error is not None else None,
                error_phase=(
                    # A Continue runs as a known persona and never routes.
                    error_phase_of(error[0], persona_known=True, routed=False).value
                    if error is not None
                    else None
                ),
                # A Stop is not an error: no exception class.
                error_type=(
                    continue_error_type if error is not None and error[0] != "stopped" else None
                ),
            )
        except Exception:
            logger.exception("Failed to write audit event for continue turn in %s", conv_id)
        if dbg_token is not None:
            debug_mode_ctx.reset(dbg_token)
        request_id_ctx.reset(rid_token)
        if continue_claim is not None:
            if ctx.hands_back and continue_abandoned:
                # The process is shutting down: back to the queue, uncounted.
                await _hand_back_and_announce(actor.id, conv_id, *continue_claim)
            else:
                await end_turn_attempt(*continue_claim)
        # A Continue has no prompt of its own - the closing
        # `conversation_activity` is whatever the rows say now.
        ctx.set_outcome(None)

    if combined is None:
        if error is not None:
            code, detail = error
            await _safe_send(websocket, {**_error_frame(code, detail), "turn_id": frame_turn_id})
        return
    await _safe_send(
        websocket,
        {
            "type": "response",
            "turn_id": frame_turn_id,
            "content": combined,
            "clarification": False,
            "files": [],
            "skills_changed": False,
            "suggested_prompt": None,
            "message_id": str(message_id),
            "cut_off": still_cut_off is not None or stopped_reason is not None,
            "cut_off_reason": stopped_reason
            or (still_cut_off.reason if still_cut_off is not None else None),
            "user_message_id": None,
            "wrote_tools": [],
            # The answer's usage so far plus this Continue's.
            **_merged_usage_field(continued_usage, continue_token_usage, continue_cost, actor),
        },
    )


def _merged_usage_field(
    prior: dict | None, token_usage: dict | None, snapshot: UsageCost | None, actor: Actor
) -> dict[str, Any]:
    """``{"usage": ...}`` for a Continue's `response` frame: what
    the answer carried so far (*prior*, read before this Continue's row was
    written) merged with this Continue's own, under the same visibility rule as
    any turn - the key is left out when the user may see none."""
    own = usage_from_snapshot(token_usage, snapshot, visibility_of(actor))
    merged = merge_usage(prior, own)
    return {"usage": merged} if merged is not None else {}


def _usage_field(
    token_usage: dict | None, snapshot: UsageCost | None, actor: Actor
) -> dict[str, Any]:
    """``{"usage": ...}`` for a `response` frame when *actor* may see the turn's
    usage, else ``{}`` - the key is left out, never sent empty."""
    usage = usage_from_snapshot(token_usage, snapshot, visibility_of(actor))
    return {"usage": usage} if usage is not None else {}


def _routed_uuid(routed: dict | None, key: str) -> UUID | None:
    """A UUID out of a ``group_routed`` payload, or ``None``."""
    try:
        return UUID(str((routed or {}).get(key)))
    except (ValueError, AttributeError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _error_frame(
    code: str,
    detail: str,
    *,
    user_message_id: UUID | None = None,
    wrote_tools: list[str] | None = None,
    retryable: bool | None = None,
    skills_changed: bool = False,
    workspace_daemons_restarted: bool = False,
) -> dict:
    """Every `error` frame this endpoint sends (``ErrorFrame``'s shape).

    ``retryable`` comes from the code alone, through the one
    classification (``backend.api.schemas.chat.error_retryable``);
    ``wrote_tools`` and ``user_message_id`` are the turn's (empty / null
    for a failure before the prompt was stored). *retryable* overrides the
    code's class in one case only: a failure after the turn's answer was
    stored is never retryable."""
    frame = {
        "type": "error",
        "code": code,
        "detail": detail,
        "retryable": error_retryable(code) if retryable is None else retryable,
        "wrote_tools": list(wrote_tools or []),
        "skills_changed": skills_changed,
        "user_message_id": str(user_message_id) if user_message_id is not None else None,
    }
    if workspace_daemons_restarted:
        # Only a stopped turn's frame, and only when the runner restarted the daemons: every
        # other error frame is what it always was.
        frame["workspace_daemons_restarted"] = True
    return frame


async def _build_attachment_refs(
    user_id: UUID,
    conv_id: UUID,
    user_message_id: UUID,
    raw_files: list[tuple[bytes, str, str | None]],
    size_overrides: dict[int, int] | None = None,
) -> list[AttachmentRef]:
    """The ``AttachmentRef`` list of a turn.

    One ref per file of THIS turn, numbered as it was uploaded
    (``<attachment:0>`` ...): its stored id, and — unless it is sandbox-only —
    its bytes for substitution into an MCP argument. Then, when a persona
    of the conversation attaches an execution environment or a service
    (``conversation_files_allowed``), the newest
    ``ENVIRONMENT_EARLIER_ATTACHMENTS_LISTED`` attachments of EARLIER
    messages, numbered after this turn's, with no bytes: they exist for the
    environment's ``import_attachment`` and for a service's token arguments,
    which read them through the conversation-scoped service."""
    refs: list[AttachmentRef] = []
    ids = await message_attachment_ids(user_message_id) if raw_files else []
    for i, (raw_bytes, media_type, filename) in enumerate(raw_files):
        sandbox_only = is_sandbox_only_media_type(media_type)
        refs.append(
            AttachmentRef(
                index=i,
                media_type=media_type,
                data=b"" if sandbox_only else raw_bytes,
                filename=filename,
                attachment_id=ids[i] if i < len(ids) else None,
                data_available=not sandbox_only,
                byte_size=(size_overrides or {}).get(i, len(raw_bytes)),
                sandbox_only=sandbox_only,
            )
        )
    if await conversation_files_allowed(user_id, conversation_id=conv_id, persona_ids=[]):
        for meta in await earlier_attachment_metas(
            conversation_id=conv_id,
            user_id=user_id,
            limit=ENVIRONMENT_EARLIER_ATTACHMENTS_LISTED,
            exclude_message_id=user_message_id,
        ):
            refs.append(
                AttachmentRef(
                    index=len(refs),
                    media_type=meta.media_type,
                    data=b"",
                    filename=meta.filename,
                    attachment_id=meta.attachment_id,
                    data_available=False,
                    byte_size=meta.byte_size,
                    earlier_turn=True,
                )
            )
    return refs


async def _store_reply_files(
    message_id: UUID, user_id: UUID, collector: OutputCollector, conv_id: UUID
) -> list[dict]:
    """Store the files the turn's environments delivered as attachments of
    the reply *message_id* and return the ``response`` frame's ``files``
    entries. A failure to store is logged and delivers none (the answer
    itself is already stored)."""
    metas: list[AttachmentMeta] = []
    if collector.carried:
        # The files delivered before the turn paused were stored
        # at the pause; they join the reply first, in delivery order.
        try:
            metas.extend(
                await adopt_pending_delivered_files(
                    message_id=message_id,
                    user_id=user_id,
                    conversation_id=conv_id,
                    attachment_ids=[i for i, _s in collector.carried],
                )
            )
        except Exception:
            logger.exception("Failed to adopt the carried files for conversation %s", conv_id)
        collector.carried = []
    if collector.files:
        try:
            metas.extend(
                await persist_delivered_files(
                    message_id=message_id,
                    user_id=user_id,
                    files=[(f.data, f.media_type, f.name) for f in collector.files],
                )
            )
        except Exception:
            logger.exception("Failed to store delivered files for conversation %s", conv_id)
    return [
        {
            "id": str(m.attachment_id),
            "filename": m.filename or "file",
            "media_type": m.media_type,
            "byte_size": m.byte_size,
        }
        for m in metas
    ]


async def _attachment_modality_refusal(
    user_id: UUID,
    raw_files: list[tuple[bytes, str, str | None]],
    *,
    conversation_id: UUID | None,
    persona_ids: list[UUID],
    skill_id: UUID | None,
) -> tuple[str, str] | None:
    """``(code, detail)`` when no candidate answering model can read one of
    *raw_files*, else ``None`` (also when there are none, or the gate cannot
    apply — no candidate persona with a model; the turn then proceeds and
    fails later as before)."""
    if not raw_files:
        return None
    supported = await get_answering_modalities(
        user_id,
        conversation_id=conversation_id,
        persona_ids=persona_ids,
        skill_id=skill_id,
    )
    if supported is None:
        return None
    for _rb, mt, _fn in raw_files:
        required = modality_for_media_type(mt)
        if required is not None and required not in supported:
            if required == Modality.DOCUMENT:
                return (
                    "model_no_document_support",
                    "The current model doesn't support document input.",
                )
            return "model_no_image_support", "The current model doesn't support image input."
    return None


async def _auth(
    token: str | None,
    csrf: str | None,
    websocket: WebSocket,
    db: "AsyncSession",
) -> "User":
    """``_authenticate``, then end the read transaction on EVERY branch.

    The session-token path already commits; the dev-bypass and legacy IdP-JWT
    branches only read, which leaves ``db`` inside a transaction - and its
    connection checked out - while the next seam session opens on top. The
    seam's sessions are ``expire_on_commit=False``, so the row stays readable.
    """
    user = await _authenticate(token, csrf, websocket, db)
    if db.in_transaction():
        await db.commit()
    return user


async def _authenticate(
    token: str | None,
    csrf: str | None,
    websocket: WebSocket,
    db: "AsyncSession",
) -> "User":
    """Authenticate the WS credentials and return the ORM ``User`` on *db*.

    Returns the ORM ``User`` bound to the caller's session; every caller turns it into a frozen
    ``Actor`` immediately and
    never reads the row again — a rollback on that session
    expires the row, and an attribute read off it afterwards raises. The
    queries themselves live in ``backend.auth`` helpers; this function writes
    none.
    """
    # --- Bearer token path (Electron / native) ---
    if token:
        bypass_enabled = env_bool(ENV_DEV_AUTH_BYPASS, DEFAULT_DEV_AUTH_BYPASS)
        dev_token = dev_auth_token()
        if bypass_enabled and token == dev_token:
            logger.warning("DEV AUTH BYPASS used — WebSocket authenticated as dev admin")
            return await get_or_create_dev_admin(db)

        _warn_if_dev_token_with_bypass_disabled(token)

        # (1) Try CollHive session token first.
        session_id = parse_session_token(token)
        if session_id is not None:
            try:
                _, user = await load_and_renew_session(token, db, check_csrf=False)
                return user
            except Exception:
                raise ValueError("Session validation failed") from None

        # (2) Fall back to IdP-JWT (removed).
        return await resolve_idp_user(token, db)

    # --- Session cookie path (web browser) ---
    from backend.auth.session import _COOKIE_NAME, validate_ws_session

    cookie = websocket.cookies.get(_COOKIE_NAME)
    if cookie:
        return await validate_ws_session(cookie, csrf, db)

    raise ValueError("Missing auth credentials")


def _should_stream(mode: str, client_wants: bool) -> bool:
    if mode == DetailedViewMode.LOCKED_ON:
        return True
    if mode == DetailedViewMode.LOCKED_OFF:
        return False
    return client_wants


async def _dispatch_local_tool_via_relay(
    user_id: UUID,
    server_id: UUID,
    server_label: str,
    tool: str,
    arguments: dict,
    command: str = "",
    args: list[str] | None = None,
    env: dict | None = None,
    *,
    can_pause: bool = False,
) -> dict:
    """Dispatch a local tool call via the per-user relay registry.

    Resolves the user's currently-registered relay-capable connection (their
    Electron desktop) from the in-memory registry and delegates to the
    underlying :func:`_dispatch_local_tool` worker.

    A desktop connected to ANOTHER process is reached over the bus
    (``backend.api.relay_bus``): the request goes to
    the user's channel and the process holding the desktop answers.

    With no relay-capable connection registered for the user on any process
    (the Electron desktop app is not running or hasn't announced capability
    yet; nobody accepts the request within the presence timeout) a turn that
    can pause (*can_pause*) PAUSES -
    :class:`~backend.agents.exceptions.TurnPausedError` ``desktop``: nothing is
    dispatched, the turn holds no task, and the user's next ``relay_announce``
    resumes it. A caller that cannot pause gets today's
    :class:`~backend.mcp_client.client.McpCallError` instead, caught by the
    ``except (McpCallError, WrapperDispatchError)`` handler in
    :func:`_process_turn` as a clean ``tool_error`` frame.
    """
    conn = relay_registry.get_active(str(user_id))
    no_relay = (
        "Local tools require the CollHive desktop app running and signed in as you, "
        "but no desktop relay is currently connected."
    )
    if conn is None:
        # Not on this process - the desktop may be connected to another one;
        # ask the others over the bus. Nobody
        # accepting within the presence timeout means no desktop anywhere.
        params = {
            "server_id": str(server_id),
            "server_label": server_label,
            "tool": tool,
            "arguments": arguments,
            "command": command,
            "args": list(args) if args is not None else [],
            "env": env,
        }
        try:
            relayed = await relay_bus.request(get_turn_runner(), user_id, params)
        except relay_bus.RelayError as exc:
            raise McpCallError(str(exc)) from None
        if relayed is not None:
            return relayed
        if can_pause:
            raise TurnPausedError("desktop", fallback_message=no_relay)
        raise McpCallError(no_relay)
    try:
        return await _dispatch_local_tool(
            conn.websocket,
            conn.pending_replies,
            server_id,
            server_label,
            tool,
            arguments,
            command=command,
            args=args,
            env=env,
        )
    except TurnPausedError as paused:
        # The connection is dead: take it out of the registry first, so nothing
        # (the resume that follows a pause) is routed to it again.
        relay_registry.deregister(str(user_id), conn)
        if can_pause:
            raise
        raise McpCallError(paused.fallback_message) from None


async def _forward_local_dispatch(conn: RelayConnection, params: dict) -> dict:
    """The desktop's process answering another process's relayed call: runs it on the desktop's
    connection exactly as a local call
    is, mapping the outcomes to ``relay_bus``'s answers."""
    try:
        return await _dispatch_local_tool(
            conn.websocket,
            conn.pending_replies,
            UUID(str(params["server_id"])),
            str(params.get("server_label") or ""),
            str(params["tool"]),
            params.get("arguments") or {},
            command=str(params.get("command") or ""),
            args=list(params.get("args") or []),
            env=params.get("env"),
        )
    except TurnPausedError as exc:
        raise relay_bus.RelayNotSent(exc.fallback_message) from None
    except McpCallError as exc:
        raise relay_bus.RelayError(str(exc)) from None


async def _dispatch_local_tool(
    websocket: WebSocket,
    pending_replies: PendingReplyRegistry,
    server_id: UUID,
    server_label: str,
    tool: str,
    arguments: dict,
    command: str = "",
    args: list[str] | None = None,
    env: dict | None = None,
) -> dict:
    """Dispatch a tool call to the local Electron relay over the turn's own WebSocket.

    The frame names the server by ``server_id`` (decision
    2026-10-20: the desktop keys its process pool, consents and discovery by
    id); ``server_display_name`` rides along purely as the label the desktop
    shows in its consent prompt — it is never a key.

    Sends a ``local_dispatch_request`` frame (including the server's launch config
    so the client can spawn the stdio process on first use), then awaits the matching
    ``local_dispatch_result`` reply from the client.

    ``command``/``args``/``env`` come from the server's ``LocalMcpServer`` sidecar row
    and are forwarded in the frame so the client can spawn the stdio server on first use.

    Returns the result dict (the ``result`` key from the reply frame) on success.
    Raises ``McpCallError`` on timeout or an ``ok: false`` reply, and
    ``TurnPausedError`` ``desktop`` when the request could not even be sent (the
    desktop is gone: nothing was dispatched).

    A desktop that disconnects WHILE the call waits does not fail the turn: the call is answered
    with an
    error-shaped result saying its outcome was lost and that it was not sent
    again (``CALL_DESKTOP_LOST_RESULT``), which the model sees and the repeat
    guard ignores; a later local call then pauses as above. A cancellation of
    the turn itself (Stop, shutdown) is never swallowed.
    """
    request_id = uuid4().hex
    pending_replies.register(request_id)
    frame: dict = {
        "type": "local_dispatch_request",
        "request_id": request_id,
        "server_id": str(server_id),
        "server_display_name": server_label,
        "tool": tool,
        "arguments": arguments,
        "command": command,
        "args": list(args) if args is not None else [],
    }
    if env is not None:
        frame["env"] = env
    try:
        await websocket.send_json(frame)
    except Exception as exc:
        # The request never reached the desktop, so nothing was dispatched.
        pending_replies.cancel_all()
        closed = isinstance(exc, (WebSocketDisconnect, ConnectionError)) or (
            isinstance(exc, RuntimeError)
            and any(w in str(exc).lower() for w in ("close", "not connected"))
        )
        if not closed:
            # Any other send failure is a tool error, as before: only a gone desktop is a pause.
            raise McpCallError(
                f"Local relay dispatch failed: could not send request to client: {exc}"
            ) from exc
        raise TurnPausedError(
            "desktop",
            fallback_message=(
                f"Local relay dispatch failed: could not send request to client: {exc}"
            ),
        ) from exc

    timeout = LOCAL_DISPATCH_TIMEOUT_SECONDS
    try:
        reply = await pending_replies.await_reply(request_id, timeout=timeout)
    except TimeoutError:
        raise McpCallError(
            f"Local relay timed out after {timeout:.0f}s "
            f"waiting for {server_label!r}/{tool!r} result"
        ) from None
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            # The turn itself was cancelled (Stop, shutdown): never swallowed.
            raise
        # The reply's future was cancelled with the desktop's connection: the
        # call was sent, its result is lost, and it is NOT sent again.
        logger.warning(
            "The desktop disconnected during %r/%r; the call's result was lost",
            server_label,
            tool,
        )
        return {"isError": True, "content": [{"type": "text", "text": CALL_DESKTOP_LOST_RESULT}]}

    # Reply frame protocol: {ok: true, result: {...}} or {ok: false, error: {code, message}}
    if not reply.get("ok", False):
        err = reply.get("error") or {}
        code = err.get("code", "unknown") if isinstance(err, dict) else "unknown"
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        raise McpCallError(f"Local relay error from {server_label!r}/{tool!r}: [{code}] {msg}")

    return reply.get("result") or {}


async def _ask_to_continue(
    turn_id: str,
    calls_made: int,
    soft_limit: int,
    hard_limit: int | None,
) -> bool | None:
    """The soft tool-call limit's question, as a PAUSE.

    The turn does not wait for the answer: it raises ``TurnPausedError``
    ``tool_limit`` and the turn's task ends. ``_process_turn`` stores the
    checkpoint (the gathered calls, these numbers, the turn's frame id), marks
    the prompt ``paused`` and sends the ``tool_limit_prompt`` frame. The
    question has no time limit and survives a reload or a restart; Continue or
    Stop here resumes the turn as a new attempt
    (``backend.api.chat_pauses.answer_paused_question``).
    """
    raise TurnPausedError(
        TurnWaitReason.TOOL_LIMIT.value,
        calls_made=calls_made,
        soft_limit=soft_limit,
        hard_limit=hard_limit,
    )


async def _send_chunk_frame(
    websocket: WebSocket, turn_id: str, content: str, offset: int | None = None
) -> None:
    """Send a text_chunk frame. Does NOT swallow exceptions — WebSocketDisconnect propagates.

    *offset* is where the chunk starts in the text streamed
    since the turn began or its last ``stream_reset``. A client appends a chunk
    only when it continues the text it has (one that follows the
    turn from a reload holds a chunk that starts further on until the snapshot
    of the text so far covers the gap, and takes only the tail of one that
    straddles the end of its text) - never a fragment that skips text.

    Starlette raises RuntimeError("Cannot call 'send' once a close message has been sent")
    when the socket is already closed.  Re-raise it as WebSocketDisconnect so the turn's
    except-WebSocketDisconnect handler catches it as a clean client-disconnect rather than
    an unexpected turn crash.
    """
    try:
        frame: dict = {"type": "text_chunk", "turn_id": turn_id, "content": content}
        if offset is not None:
            frame["offset"] = offset
        await websocket.send_json(frame)
    except RuntimeError as exc:
        raise WebSocketDisconnect(code=1006) from exc


async def _send_stream_reset_frame(
    websocket: WebSocket, turn_id: str, reason: str, model: str
) -> None:
    """Send the turn's `stream_reset` frame (``StreamResetFrame``).

    Like ``_send_chunk_frame`` it does not swallow a send failure: a closed
    socket raises ``WebSocketDisconnect``, so the turn ends as a client
    disconnect instead of regenerating an answer nobody receives.
    """
    try:
        await websocket.send_json(
            {"type": "stream_reset", "turn_id": turn_id, "reason": reason, "model": model}
        )
    except RuntimeError as exc:
        raise WebSocketDisconnect(code=1006) from exc


# The only `group_routed` payload keys the ungated `routed` frame carries.
_ROUTED_FRAME_KEYS = frozenset({"persona_id", "persona_name", "persona_icon_url"})

# The automatic model recovery the employee sees in the
# pending bubble whatever the Detailed view setting — `llm_retrying` (the
# one retry on a transient error) and `llm_fallback` (the move to the
# persona's backup model). Their `recovery` frame carries the event type
# ONLY: no model name, no status code — under `locked_off` nothing beyond
# "the model is recovering" reaches the client; the full row stays on the
# gated `trace_event`.
_RECOVERY_EVENT_TYPES = frozenset({TraceEventType.LLM_RETRYING, TraceEventType.LLM_FALLBACK})


def _recovery_frame(
    event_type: TraceEventType,
    payload: dict | None,
    should_stream_trace: bool,
    turn_id: str | None = None,
) -> dict:
    """The always-sent `recovery` frame: the event type only,
    whatever the Detailed view setting. A move to a
    backup also names the model (its display name, `model_name`) — but only
    when this turn's trace streams to the client anyway (`should_stream_trace`,
    the same gate as the `trace_event` frame), so without the debug grant a
    `locked_off` deployment, or Detailed view off, never receives a model
    name; with the grant it does, as it receives the full trace.

    a retry (`llm_retrying`) always carries its `wait_ms`,
    `attempt` and `max_attempts` — numbers only — and, under the same
    `should_stream_trace` gate, the retried model's display name.

    The frame names its own turn (`turn_id`, as the
    `trace_event`, `stream_reset` and `tool_limit_prompt` frames do), so the
    client never puts a countdown on another turn."""
    frame: dict = {"type": "recovery", "event_type": event_type.value}
    if turn_id is not None:
        frame["turn_id"] = turn_id
    p = payload or {}
    if event_type is TraceEventType.LLM_RETRYING:
        # The retry's numbers, ALWAYS sent — they name no model,
        # so they are safe under `locked_off` (the bubble's countdown).
        for key in ("wait_ms", "attempt", "max_attempts"):
            if isinstance(p.get(key), int):
                frame[key] = p[key]
        if should_stream_trace:
            name = p.get("model_display_name") or p.get("model_name")
            if name:
                frame["model_name"] = name
    elif should_stream_trace and event_type is TraceEventType.LLM_FALLBACK:
        name = p.get("to_model_display_name") or p.get("to_model")
        if name:
            frame["model_name"] = name
    return frame


class _ProgressSender:
    """The turn's ``_progress_cb``: one ``progress`` frame per
    CHANGE of what the turn is doing - a repeated kind (and server / persona
    name) sends nothing. Sent whatever the Detailed view setting, to the turn's
    own sink (so every tab and device watching the turn receives it, and the
    runner keeps the latest one for a client that attaches late). The frame
    carries a closed kind and, at most, a server's or persona's DISPLAY name -
    see ``backend.telemetry.progress``. ``reset`` forgets the last frame: answer
    text cleared the client's line, so an identical kind afterwards is news."""

    def __init__(self, websocket: WebSocket, turn_id: str | None) -> None:
        self._websocket = websocket
        self._turn_id = turn_id
        self._last: tuple[ProgressKind, str | None, str | None] | None = None

    def reset(self) -> None:
        self._last = None

    async def __call__(
        self, kind: ProgressKind, server_name: str | None, persona_name: str | None
    ) -> None:
        key = (kind, server_name, persona_name)
        if key == self._last:
            return
        self._last = key
        frame: dict = {"type": "progress", "kind": kind.value}
        if self._turn_id is not None:
            frame["turn_id"] = self._turn_id
        if server_name:
            frame["server_name"] = server_name
        if persona_name:
            frame["persona_name"] = persona_name
        await _safe_send(self._websocket, frame)


async def _send_trace_frame(
    websocket: WebSocket,
    should_stream_trace: bool,
    event_type: TraceEventType,
    sequence: int,
    actor: str,
    payload: dict | None,
    ts: datetime | None = None,
    *,
    turn_id: str | None = None,
) -> None:
    """The turn's `_trace_stream_cb` — called for every trace event written.

    The `trace_event` frame carries the prompt's `turn_id`: the background title's row arrives
    after the turn ended, and
    the client routes it to its own turn rather than whichever is current.

    a `persona_consulted` event ALWAYS gets a
    dedicated `consult` WS frame, independent of `should_stream_trace` — the
    handoff divider (`UX.md` "Chat — Handoff") is a normal-view
    element, not a detailed-view one. Its payload is exactly
    `PersonaConsultedPayload`'s keys (`target_persona_id`/
    `target_persona_name`/`target_skill_id`/`status`/`tool_calls`) — a
    persona name and opaque ids, never a skill name, which the
    redaction rule permits showing.

    A `group_routed` event ALSO ALWAYS gets a
    dedicated `routed` WS frame, for the same reason — under `locked_off`
    the divider was rendering ("consulted Finance") with a dark persona
    pill, since `Turn.persona` was built solely from the gated `trace_event`
    branch. It carries only the persona's display fields (`persona_id`/
    `persona_name`/`persona_icon_url`); an invoked skill's
    `skill_id` stays on the gated trace row.

    `llm_retrying` and `llm_fallback` ALSO always get
    a dedicated `recovery` frame — the pending bubble's "Model busy —
    retrying…" / "Switched to the backup model" line is a normal-view
    element. It carries `event_type` and `turn_id` (so the
    client drops a frame meant for another turn); on `llm_retrying` it
    always adds `wait_ms`, `attempt` and `max_attempts` (no
    model name in them). A `model_name` is added ONLY when this turn's
    trace streams (`should_stream_trace`: Detailed view on and allowed by
    `detailed_view_mode`, or the debug grant): the backup's display name
    on `llm_fallback`, the retrying model's on
    `llm_retrying`. Under `locked_off` it carries a name only
    for a turn with the debug grant. The title generator's retries
    (`TraceActor.TITLE_GENERATOR`, a background task that inherits this
    callback) send NO `recovery` frame — its rows still stream as gated
    `trace_event`s. See `_recovery_frame`.

    All three are a strict SUBSET of what an event's full trace-event payload can
    carry (e.g. `llm_response_payload`'s `response`/`messages`, or
    `skill_selected`'s `skill_name`) — no other event type gets an
    un-gated frame, and `_send_trace_frame` never forwards more than these
    two payload shapes unconditionally. See
    `test_consult_frame_streams_under_locked_off_but_trace_event_does_not`
    for the live pin: under `locked_off`, `routed`, `consult` and
    `recovery` are the ONLY trace-derived frame types ever sent for a turn —
    everything else, including a skill name or an LLM response body, streams
    in NO frame at all.

    The ordinary `trace_event` frame (every event type, `persona_consulted`
    and `group_routed` included — the trace LINE under the bubble stays
    detailed-view-gated) is unchanged: sent only when `should_stream_trace`
    is True, exactly as before this fix.
    """
    if event_type is TraceEventType.PERSONA_CONSULTED:
        await _safe_send(websocket, {"type": "consult", **(payload or {})})
    elif event_type is TraceEventType.GROUP_ROUTED:
        # The persona's display fields only — an invoked skill's `skill_id`
        # stays on the (detailed-view-gated) trace row: `GET /api/skills`
        # maps an id to a name, so an ungated id would still identify the
        # skill under `locked_off`.
        await _safe_send(
            websocket,
            {
                "type": "routed",
                **{k: v for k, v in (payload or {}).items() if k in _ROUTED_FRAME_KEYS},
            },
        )

    elif event_type is TraceEventType.CONVERSATION_SUMMARISED:
        # The thread's "Earlier messages were summarised" line is a
        # normal-view element, so the frame is sent whatever the Detailed view
        # setting. It carries NO text: `first` says whether this turn's prompt
        # is where the line goes (once per conversation), and the text is read
        # on demand (`GET /api/conversations/{id}/summary`).
        frame = {"type": "summarised", "first": bool((payload or {}).get("first"))}
        if turn_id is not None:
            frame["turn_id"] = turn_id
        await _safe_send(websocket, frame)

    elif event_type in _RECOVERY_EVENT_TYPES and actor != TraceActor.TITLE_GENERATOR:
        # The background title's model is not the
        # turn's — its retries stay in the (gated) trace, never in the
        # employee's recovery line or countdown.
        await _safe_send(
            websocket, _recovery_frame(event_type, payload, should_stream_trace, turn_id)
        )

    if not should_stream_trace:
        return

    await _safe_send(
        websocket,
        {
            "type": "trace_event",
            "event_type": event_type.value,
            "sequence": sequence,
            "actor": actor,
            "payload": payload or {},
            **({"turn_id": turn_id} if turn_id is not None else {}),
            # The event's own instant, the stored row's `timestamp`.
            **({"ts": ts.isoformat()} if ts is not None else {}),
        },
    )


async def _finishing(ctx: TurnContext, run: Awaitable[Any]) -> Any:
    """Await the model run, then mark the turn as finishing: once
    the run has returned or failed, the turn only stores its outcome, and a Stop
    is refused from then on - the client gets the finished answer, which is
    stored whole (a cancel in the middle of persistence stored a second reply,
    skipped the audit row, or left the client "working")."""
    try:
        result = await run
    except Exception:
        ctx.begin_finishing()
        raise
    ctx.begin_finishing()
    return result


async def _recover_session(db: "AsyncSession") -> None:
    """Make *db* usable again after its turn was cancelled (Stop) - possibly in
    the middle of a statement: roll back, and when even that fails (the
    connection died under the cancelled statement) close the session, which
    returns it to a clean state."""
    for _attempt in range(2):
        try:
            await db.rollback()
            return
        except Exception:
            continue
    try:
        await db.close()
    except Exception:
        logger.warning("Could not reset a cancelled turn's session", exc_info=True)


async def _safe_send(websocket: WebSocket, data: dict) -> None:
    try:
        await websocket.send_json(data)
    except Exception:
        pass


async def _safe_close(websocket: WebSocket, code: int = 1000, reason: str = "") -> None:
    try:
        await websocket.close(code=code, reason=reason)
    except Exception:
        pass


async def _generate_title_background(
    conversation_id: UUID,
    user_id: UUID,
    frame_sender: Callable[[dict], Awaitable[None]],
    *,
    audit_event_id: UUID | None = None,
) -> None:
    """Open a fresh DB session to generate a conversation title without blocking the turn.

    ``audit_event_id`` is the turn's: the title's model joins its trace."""
    async with session() as bg_db:
        await generate_title(
            bg_db,
            conversation_id,
            user_id,
            frame_sender=frame_sender,
            audit_event_id=audit_event_id,
        )
