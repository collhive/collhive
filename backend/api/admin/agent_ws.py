"""Admin MCP Assistant WebSocket endpoint (WS).

Migrates the previously-SSE admin agent transport (`backend/api/admin/agent.py`,
now HTTP-only for conversation read/reset) to a WebSocket, reusing the
employee chat's WS auth pattern (`backend/api/chat.py::_auth`) and
frame-routing infrastructure (`backend/api/ws_router.py`'s `FrameRouter` /
`PendingReplyRegistry`) so the confirm-before-mutating gate
uses the SAME within-turn request/reply primitive as the Local MCP Relay
dance, instead of inventing a second one.

The transport is behavior-preserving. It adds the
confirm mechanism on top: every mutating Admin Control tool call
(`backend/admin_agent/tools/automation_blocks_write.py`) is blocked mid-turn
until the admin answers a `confirm_request` frame this module sends — built
from `frame_router.pending_replies` and passed into `AdminAgent.run` as a
`confirm_cb` (see `_build_confirm_cb` below).

Protocol
--------
Client -> Server (one or more, over the connection's lifetime -- one socket
carries many turns, like `/ws/chat`):
    {"type": "prompt", "prompt": "<text>", "detailed": bool, "debug": bool,
     "file_ids": ["<uuid>"...]}      (optional, files uploaded earlier through
                                         POST /api/admin/agent/files; refused with an `error` frame,
                                         before the prompt is stored, if one is not the admin's own
                                         pending upload)
    {"type": "confirm_reply", "request_id": "<uuid>", "approved": bool}

Server -> Client (sent mid-turn, zero or more times per turn, one per
mutating tool call the model attempts, for `confirm_request`):
    {"type": "text",        "content": "..."}   (+ "cut_off", "cut_off_reason" when cut off)
    {"type": "action",      "action_type": "...", ...}
    {"type": "trace_event", "event_type": "...", "sequence": N, "actor": "...", "payload": {...}}
    {"type": "confirm_request", "request_id": "<uuid>", "tool": "<tool_name>", "arguments": {...}}
    {"type": "file", "id": "<uuid>", "token": "<attachment:N>", "name": "...",
     "content_type": "...", "size": N, "direction": "download"}
                                          (a file a tool produced this turn, before `done`; the
                                           bytes come from GET /api/admin/agent/files/{id})
    {"type": "done"}
    {"type": "error",       "detail": "..."}

`confirm_request.arguments` is a HUMAN-READABLE reduction of the tool call's
raw arguments (see `_humanize_confirm_args`) — scalar fields only, secrets/
large blobs (`config`/`parameter_schema`/`caps`/anything matching a
secret-ish key substring, and every field a tool declares in `secret_args`)
stripped, long strings truncated. Never the raw arguments dict verbatim.

Secret values: a value the admin types into a tool call that declares it a
`secret_args` field (a service secret, a definition source's token) is collected for the turn
(`wrapper.turn_secret_values`) and, once the turn is over, scrubbed from the debug trace events,
the answer and the admin's stored prompt before anything is sent or stored.

A `confirm_reply` with no reply within `ADMIN_CONFIRM_TIMEOUT_SECONDS`
(`backend/constants.py`) is treated identically to `{"approved": false}` — a
timeout is a decline, not a hang.

Auth
----
Bearer token only, sent as the first frame `{"type":"auth","token":...}` (the
deprecated `?token=` query form still works; a URL is logged) -- the
admin portal (`apps/admin`) always authenticates with a bearer token, never the
employee web app's (`apps/web`) cookie session, so there is no cookie/CSRF
branch here (unlike `chat.py::_auth`). The auth itself lives at the auth
boundary --
`backend.auth.jwt.authenticate_admin_ws` (previously this module's
`_authenticate_admin`): a faithful duplication of `chat.py::_auth`'s bearer
path (dev-bypass -> CollHive session token -> IdP-JWT fallback), PLUS the same
admin-role gate `backend.api.admin.deps.get_admin_user` enforces for the HTTP
admin API. It owns its session and returns a frozen `Actor`. A user who
authenticates but is not an admin is refused a socket -- auth runs once on
connect AND again at the top of every turn (mirrors chat.py, guards against a
role change / session revocation mid-connection).

FrameRouter / PendingReplyRegistry are wired into the connection and
ARE used: `_process_admin_turn` builds a `confirm_cb` from
`frame_router.pending_replies` (`_build_confirm_cb` below) and threads it into
`AdminAgent.run` for the duration of the turn.
"""

import asyncio
import logging
import uuid as _uuid
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from backend.admin_agent.agent import AdminAgent, AdminAgentResponse
from backend.admin_agent.scrub import DEBUG_TRUNCATION_CHARS, is_debug_payload_event, scrub
from backend.admin_agent.tools import AdminTool, ConfirmCallback
from backend.admin_agent.tools.wrapper import turn_secret_values
from backend.agents.llm import debug_mode_ctx
from backend.api.ws_router import FrameRouter, PendingReplyRegistry, read_auth_frame
from backend.auth.jwt import authenticate_admin_ws
from backend.constants import ADMIN_CONFIRM_TIMEOUT_SECONDS, ADMIN_MODEL_REFUSED_DETAIL
from backend.db.constants import TraceEventType
from backend.providers.refusal import classify_model_refusal, log_model_refusal
from backend.services import admin_chat_files
from backend.services.actor import Actor
from backend.services.admin_chat import (
    load_history_for_llm,
    persist_assistant_message,
    persist_user_message,
    scrub_conversation,
)
from backend.services.confirm_details import approved_confirm_details
from backend.services.debug_gate import debug_payloads_allowed
from backend.services.errors import ValidationError
from backend.telemetry.writer import _trace_stream_cb

logger = logging.getLogger(__name__)

router = APIRouter(tags=["admin-agent-ws"])


@router.websocket("/ws/admin/agent")
async def admin_agent_websocket(websocket: WebSocket, token: str | None = None) -> None:
    # `token` (the query form) is DEPRECATED: a URL is logged. Clients send the token in the
    # first frame (`{"type":"auth","token":...}`); the query form stays only for the parked
    # native apps and stale clients, and is removed in the release ARCHITECTURE.md names.
    await _handle_admin_agent(websocket, token)


async def _handle_admin_agent(websocket: WebSocket, token: str | None) -> None:
    await websocket.accept()
    logger.info("Admin agent WS accepted: hasToken=%s", bool(token))

    # --- initial auth (one-shot; establishes the admin identity for logging) -----
    try:
        if not token:
            token = await read_auth_frame(websocket)
        admin = await authenticate_admin_ws(token)
    except Exception:
        logger.warning("Admin agent WS auth failed", exc_info=True)
        await _safe_close(websocket, code=4001, reason="Unauthorized")
        return
    logger.info("Admin agent WS authenticated: user=%s", admin.email)

    # --- persistent message loop — one connection, many turns --------------------
    # Mirrors chat.py's FrameRouter wiring exactly, incl. the placeholder-then-
    # replace dance so the turn handler's closure can capture
    # frame_router.pending_replies — used, to build each turn's
    # confirm_cb (see _build_confirm_cb / _process_admin_turn below).

    async def _stub_handler(_data: dict) -> None:  # pragma: no cover
        pass

    frame_router = FrameRouter(websocket, _stub_handler)

    async def _turn_handler(data: dict) -> None:
        # Per-turn: re-validate auth (role/session may have changed since
        # connect), then process. No session is held here — auth owns its own
        # (`authenticate_admin_ws`), and every DB touch inside the turn goes
        # through a service that owns its own too, so no connection
        # is pinned across the turn's LLM calls.
        try:
            current_admin = await authenticate_admin_ws(token)
        except Exception:
            logger.warning("Admin agent WS per-turn auth failed for %s", admin.email, exc_info=True)
            await _safe_send(
                websocket,
                {"type": "error", "detail": "Session expired; please sign in again"},
            )
            await _safe_close(websocket, code=4001, reason="Session expired")
            return

        await _process_admin_turn(
            websocket, current_admin, data, frame_router.pending_replies, token
        )
        # frame_router loops back to receive the next frame.

    # Replace the stub now that frame_router is in scope for _turn_handler.
    frame_router._turn_handler = _turn_handler  # type: ignore[method-assign]

    try:
        await frame_router.run()
    except WebSocketDisconnect as exc:
        logger.info(
            "Admin agent WS disconnected for user %s (code=%s reason=%r)",
            admin.email,
            getattr(exc, "code", "?"),
            getattr(exc, "reason", None),
        )
    finally:
        frame_router.close()


async def _process_admin_turn(
    websocket: WebSocket,
    admin: Actor,
    data: dict,
    pending_replies: PendingReplyRegistry,
    token: str | None,
) -> None:
    """Process a single admin-agent turn inside the persistent-WS loop."""
    prompt = data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        await _safe_send(websocket, {"type": "error", "detail": "prompt is required"})
        return

    detailed = bool(data.get("detailed", False))

    # Files the admin attached (uploaded through the REST route first). Checked
    # BEFORE the prompt is stored, so a stale chip leaves no half-turn behind.
    try:
        file_ids = [UUID(str(f)) for f in (data.get("file_ids") or [])]
        attached = await admin_chat_files.validate_uploads(admin.id, file_ids)
    except (ValueError, TypeError):
        await _safe_send(websocket, {"type": "error", "detail": "file_ids must be file ids"})
        return
    except ValidationError as exc:
        await _safe_send(websocket, {"type": "error", "detail": str(exc)})
        return

    # Debug gate: the caller's per-user grant + the turn's own
    # debug flag, nothing else. Recomputed per turn — the Actor is re-built
    # from a freshly loaded row by this turn's auth, so a revoked grant stops
    # debug on the next turn.
    enable_debug = debug_payloads_allowed(admin, requested=bool(data.get("debug", False)))

    # --- load/create conversation and capture history BEFORE persisting user msg
    message_history: list[dict] = []
    try:
        message_history = await load_history_for_llm(admin.id)
    except Exception:
        logger.exception("Failed to load admin conversation history for user %s", admin.id)

    # --- persist user message ------------------------------------------------
    user_message_id: UUID | None = None
    try:
        user_message_id = await persist_user_message(admin.id, prompt)
        if attached:
            await admin_chat_files.link_uploads(admin.id, user_message_id, [f.id for f in attached])
    except Exception:
        logger.exception("Failed to persist admin user message for user %s", admin.id)
    # The model reads the files by token, name, type and size - never the bytes.
    model_prompt = prompt + admin_chat_files.prompt_note(attached)

    # --- set up trace collection queue ---------------------------------------
    trace_queue: asyncio.Queue[dict] = asyncio.Queue()
    cb_token = None
    if detailed or enable_debug:

        async def _trace_cb(event_type, sequence, actor, payload, _ts=None):
            trace_queue.put_nowait(
                {
                    "event_type": event_type.value,
                    "sequence": sequence,
                    "actor": actor,
                    "payload": payload,
                }
            )

        cb_token = _trace_stream_cb.set(_trace_cb)

    dbg_token = None
    if enable_debug:
        dbg_token = debug_mode_ctx.set(True)

    audit_event_id = uuid4()
    seq = [0]
    # Files the turn's tools produce are stamped with this id and only this turn takes them.
    turn_token = admin_chat_files.current_turn.set(audit_event_id)

    # The secret values the admin typed into this turn's tool calls (``secret_args``), collected as
    # the calls arrive and scrubbed from everything the turn sends or stores once it is over.
    secret_values: list[str] = []
    secrets_token = turn_secret_values.set(secret_values)

    # --- confirm_cb ----------------------------------------
    # Built fresh per turn (closes over THIS turn's websocket/pending_replies),
    # forwarded unconditionally to AdminAgent.run — it is only ever consulted
    # by run_admin_tool's confirm-gate for a mutating tool call.
    confirm_cb = _build_confirm_cb(websocket, pending_replies, lambda: authenticate_admin_ws(token))

    # --- run agent -----------------------------------------------------------
    # `admin` IS already the frozen `Actor` the service layer takes
    # (`authenticate_admin_ws` checks `users.role` at the auth boundary).
    try:
        result: AdminAgentResponse = await AdminAgent().run(
            prompt=model_prompt,
            audit_event_id=audit_event_id,
            seq=seq,
            message_history=message_history or None,
            actor=admin,
            confirm_cb=confirm_cb,
        )
    except Exception as exc:
        # A permanent provider refusal (credits, card, key,
        # unknown model) is the account's problem — one WARNING, no
        # traceback, and an error that names the cause (admin-only socket,
        # so the provider's own text is shown). Anything else is unexpected.
        refusal = classify_model_refusal(exc)
        if refusal is None:
            logger.exception("Admin agent error for user %s", admin.id)
            detail = str(exc)
        else:
            log_model_refusal(logger, f"Admin agent turn for user {admin.id}", exc, refusal)
            detail = ADMIN_MODEL_REFUSED_DETAIL.format(summary=refusal.summary())
        # Files the failed turn's tools already produced are still the admin's: sent before the
        # error, and kept with this turn's own prompt (there is no stored reply to carry them).
        await _send_turn_files(websocket, admin.id, audit_event_id)
        if user_message_id is not None:
            try:
                await admin_chat_files.link_pending_downloads(
                    admin.id, audit_event_id, user_message_id
                )
            except Exception:
                logger.exception("Failed to keep the files of a failed admin turn (%s)", admin.id)
        await _safe_send(websocket, {"type": "error", "detail": detail})
        # A failed turn may already have carried a secret value to a tool: the stored prompt
        # loses it like a finished turn's does.
        await _scrub_stored_prompt(admin.id, secret_values)
        return
    finally:
        if dbg_token is not None:
            debug_mode_ctx.reset(dbg_token)
        if cb_token is not None:
            _trace_stream_cb.reset(cb_token)
        turn_secret_values.reset(secrets_token)
        admin_chat_files.current_turn.reset(turn_token)

    # Let scheduled trace tasks run before draining the queue
    await asyncio.sleep(0)

    # --- collect trace events ------------------------------------------------
    trace_events: list[dict] = []
    while not trace_queue.empty():
        trace_events.append(trace_queue.get_nowait())

    # --- scrub the secret values the admin typed -------------------
    # The debug payloads quote the prompt and the model's tool calls, and the answer may echo a
    # value: none of it is sent or stored with the value, and the stored prompt loses it too, so
    # no later turn's history carries it.
    if secret_values:
        trace_events = [
            scrub(
                te,
                secret_values,
                truncated_at=DEBUG_TRUNCATION_CHARS if is_debug_payload_event(te) else None,
            )
            for te in trace_events
        ]
        result = result.model_copy(update={"text": scrub(result.text, secret_values)})
        await _scrub_stored_prompt(admin.id, secret_values)

    # --- send frames -----------------------------------------------------------
    # `cut_off` — the answer ended on the model's output limit and
    # is shown as written; the panel adds the note (no Continue here).
    await _safe_send(
        websocket,
        {
            "type": "text",
            "content": result.text,
            **(
                {"cut_off": True, "cut_off_reason": result.cut_off_reason} if result.cut_off else {}
            ),
        },
    )

    for action in result.actions:
        await _safe_send(websocket, {"type": "action", **action.model_dump()})

    for te in trace_events:
        await _safe_send(websocket, {"type": "trace_event", **te})

    # Files the turn's tools produced (an export, a file a Try it sent): chips on the answer.
    await _send_turn_files(websocket, admin.id, audit_event_id)

    await _safe_send(websocket, {"type": "done"})

    # --- persist assistant message -------------------------------------------
    # an `llm_step_models` row's token usage reached this turn's
    # frames only under DEBUG, and is never kept with the message — the
    # reloaded history shows names only, like chat's (the audit trace keeps
    # the usage). The debug payloads (request and response) are live only: never stored.
    stored_trace = [_without_usage(te) for te in trace_events if not is_debug_payload_event(te)]
    try:
        answer_id = await persist_assistant_message(
            admin.id,
            result.text,
            agent_actions=[a.model_dump() for a in result.actions] or None,
            trace_events=stored_trace or None,
        )
        await admin_chat_files.link_pending_downloads(admin.id, audit_event_id, answer_id)
    except Exception:
        logger.exception("Failed to persist admin assistant message for user %s", admin.id)


async def _send_turn_files(websocket: WebSocket, user_id: UUID, turn_id: UUID) -> None:
    """One `file` frame per file THIS turn's tools produced and no reply carries yet."""
    try:
        for produced in await admin_chat_files.pending_downloads(user_id, turn_id):
            await _safe_send(
                websocket,
                {
                    "type": "file",
                    "id": str(produced.id),
                    "token": produced.token,
                    "name": produced.name,
                    "content_type": produced.content_type,
                    "size": produced.size,
                    "direction": produced.direction,
                },
            )
    except Exception:
        logger.exception("Failed to list the files of the admin turn for user %s", user_id)


async def _scrub_stored_prompt(user_id: UUID, secret_values: list[str]) -> None:
    """Remove the secret values a turn carried to its tools from EVERYTHING the admin's
    conversation stores (every prompt, answer and stored trace), not just this turn's prompt: the
    value may have been typed in an earlier turn and stored by a tool in this one."""
    if not secret_values:
        return
    try:
        await scrub_conversation(user_id, secret_values)
    except Exception:
        logger.exception("Failed to scrub a secret from the admin conversation of %s", user_id)


def _without_usage(trace_event: dict) -> dict:
    """*trace_event* with an ``llm_step_models`` row's ``usage`` left out."""
    payload = trace_event.get("payload")
    if trace_event.get("event_type") != TraceEventType.LLM_STEP_MODELS.value or not isinstance(
        payload, dict
    ):
        return trace_event
    return {**trace_event, "payload": {k: v for k, v in payload.items() if k != "usage"}}


# ---------------------------------------------------------------------------
# Confirm mechanism
# ---------------------------------------------------------------------------

# Argument keys never surfaced in a confirm_request frame — either large
# free-form blobs (never useful as a human confirmation summary) or names
# that could plausibly carry secret-shaped content. Matched as a case-
# insensitive SUBSTRING of the arg key, not an exact key set, so a future
# tool's `api_key`/`webhook_secret`/`config` field is caught without this
# list needing to be updated per-tool.
_CONFIRM_ARG_BLOCKED_SUBSTRINGS = (
    "config",
    "parameter_schema",
    "caps",
    "secret",
    "token",
    "password",
    "api_key",
    "credential",
    "env",
)
# Long scalar values (e.g. a huge description) are truncated, not dropped —
# unlike the blocked keys above, the field itself is meaningful to a human
# confirming a create/update.
_CONFIRM_ARG_MAX_STR_LEN = 200


def _humanize_confirm_args(args: dict, secret_args: tuple[str, ...] = ()) -> dict[str, Any]:
    """Reduce a tool call's raw arguments to a human-readable confirm summary.

    NEVER the raw ``args`` dict verbatim — see the module docstring's
    protocol note. Keeps only JSON-scalar values (str/int/float/bool/None)
    under a key that doesn't match ``_CONFIRM_ARG_BLOCKED_SUBSTRINGS``;
    nested dict/list values (``config``, ``caps``, ``parameter_schema``, …)
    are dropped outright rather than partially rendered — a mutating tool's
    scalar fields (``display_name``, ``kind``, ``subtype``, ``enabled``,
    ``block_id``, …) already tell the admin what's about to happen.
    """
    out: dict[str, Any] = {}
    for key, value in args.items():
        key_lower = key.lower()
        if key in secret_args:  # a value the admin typed into the chat
            continue
        if any(bad in key_lower for bad in _CONFIRM_ARG_BLOCKED_SUBSTRINGS):
            continue
        if isinstance(value, dict | list):
            continue
        if isinstance(value, str) and len(value) > _CONFIRM_ARG_MAX_STR_LEN:
            value = value[:_CONFIRM_ARG_MAX_STR_LEN] + "…"
        out[key] = value
    return out


def _build_confirm_cb(
    websocket: WebSocket,
    pending_replies: PendingReplyRegistry,
    reauthenticate: Callable[[], Awaitable[Actor]],
) -> ConfirmCallback:
    """Build this turn's ``ConfirmCallback`` (``tools/wrapper.py``) over the
    WS within-turn request/reply primitive.

    Mints a fresh ``request_id``, registers it BEFORE sending the
    ``confirm_request`` frame (the documented ordering in
    ``ws_router.py``'s "Extension point" section — a reply racing ahead of
    registration must never be possible), then awaits the reply with
    ``ADMIN_CONFIRM_TIMEOUT_SECONDS``.

    Decline and timeout are DELIBERATELY indistinguishable to the caller
    (``run_admin_tool``) — both return ``False``, never execute the tool.
    ONLY the timeout is swallowed into a decline here. Any OTHER exception
    (the socket send itself raising on a dead connection, a registry bug, …)
    is deliberately left to PROPAGATE — never silently reinterpreted as a
    decline. This matches ``ConfirmCallback``'s documented contract
    (``tools/wrapper.py``): a broken confirm mechanism must fail loudly. A
    propagated exception here surfaces as the turn's outer ``except
    Exception`` in ``_process_admin_turn`` (a normal turn-level error, same
    as any other turn crash) — the tool still never executes either way, so
    both outcomes are equally safe from a "did it run" standpoint; the
    difference is only that a genuine transport bug is never mistaken for
    (and audited as) an admin's explicit "no".

    An Approve is honoured only if the approver still authenticates as an
    admin: ``authenticate_admin_ws(token)`` is re-run after the
    reply, and a failure (deactivated, demoted, session revoked) is a decline —
    the card may have been open for up to ``ADMIN_CONFIRM_TIMEOUT_SECONDS``.
    """

    async def _confirm_cb(tool: AdminTool, args: dict) -> bool:
        request_id = str(_uuid.uuid4())
        pending_replies.register(request_id)
        frame: dict[str, Any] = {
            "type": "confirm_request",
            "request_id": request_id,
            "tool": tool.name,
            "arguments": _humanize_confirm_args(args, tool.secret_args),
        }
        # A tool that can say what it is about to do: the card
        # shows it as a table; the handler writes exactly these rows.
        details = approved_confirm_details.get()
        if details is not None:
            frame["details"] = details.to_frame()
        await websocket.send_json(frame)
        try:
            reply = await pending_replies.await_reply(
                request_id, timeout=ADMIN_CONFIRM_TIMEOUT_SECONDS
            )
        except TimeoutError:
            # asyncio.TimeoutError is an alias of the builtin TimeoutError
            # since Python 3.11 (matches chat.py's existing catch pattern).
            logger.info(
                "Admin confirm request %s for tool %r timed out — treated as decline",
                request_id,
                tool.name,
            )
            return False
        if reply.get("approved") is not True:
            return False
        try:
            await reauthenticate()
        except Exception:
            logger.warning(
                "Admin confirm request %s for tool %r approved but the approver no longer "
                "authenticates as an admin — treated as decline",
                request_id,
                tool.name,
                exc_info=True,
            )
            return False
        return True

    return _confirm_cb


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
