"""A tool call's live view, the backend's half (pure: no database, no I/O except the frame sender).

What lives here:

- **When a call streams** (``service_stream_spec``, ``environment_stream_spec``): the one place
  that decides whether the runner is sent a ``stream`` spec. A service tool streams when it is in
  the revision's effective streaming tools (the definition's ``stream.tools`` with the admin's
  switches), the image was built with a shim that can stream, the service is not a stdio MCP
  server, and a service that also runs daemons has the statement that none of them draws what is
  streamed. An environment tool streams when it is a DECLARED tool whose ``live_view`` flag is
  on. Never the exec tool, a helper script run through it, or any built-in.
- **The access handle** (``mint_handle`` / ``read_handle``): an HMAC-signed value in the
  ``tool_live`` frame that the client sends back (in a request body, never a URL) to open the
  view. It names the owner, the runner, the sandbox and the call, and expires with the call's own
  timeout, so any web process can serve the stream without a table. See ARCHITECTURE.md.
- **What a call leaves behind** (``kept_frame``, ``trace_counts``): the last frame as a file, and
  the counts for the call's trace row (never a caption or an image).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from backend.constants import (
    DEFAULT_WEB_SESSION_SIGNING_KEY,
    ENV_WEB_SESSION_SIGNING_KEY,
    LIVE_VIEW_FILE_NAME_MAX_CHARS,
    LIVE_VIEW_HANDLE_KEY_LABEL,
    LIVE_VIEW_HANDLE_MARGIN_SECONDS,
    LIVE_VIEW_HANDLE_VERSION,
    SERVICE_STREAM_MIN_RUNTIME_VERSION,
    env_str,
)
from backend.environments.context import (
    DeliveredFile,
    environment_status_cb,
    turn_output_collector,
    turn_session_owner,
)
from backend.sandbox_runner.schemas import StreamSpec, StreamSummary

logger = logging.getLogger(__name__)

#: The definition's kind names and the runner's.
_RUNNER_KIND = {"video": "frame", "text": "text"}

HandleKind = Literal["call", "service"]


def runner_kinds(kinds: Any) -> list[str]:
    """The runner's kinds (``frame``, ``text``) for a stored list of ``video`` / ``text``,
    in a fixed order, unknown names dropped. Empty means nothing to stream."""
    names = {str(getattr(k, "value", k)) for k in (kinds or [])}
    return [_RUNNER_KIND[k] for k in ("video", "text") if k in names]


# --- when a call streams ------------------------------------------------------------------


def service_stream_spec(info: Any, tool: str, call_id: str) -> StreamSpec | None:
    """The spec a call of *tool* of the service *info* (a ``ServiceCallInfo``) carries, or None.
    Never for a stdio MCP service, a tool that is not streaming, an image whose shim predates
    the live view, a hook, or a service with daemons that has not made the daemon statement."""
    if info.runtime not in ("python", "node") or tool not in info.stream_tools:
        return None
    if (info.image_runtime_version or 0) < SERVICE_STREAM_MIN_RUNTIME_VERSION:
        return None
    if info.daemons and not info.stream_daemon_safe:
        return None
    kinds = runner_kinds(info.stream_kinds)
    if not kinds:
        return None
    return StreamSpec(
        call_id=call_id,
        max_fps=info.stream_max_fps,
        max_frame_bytes=info.stream_max_frame_bytes,
        kinds=kinds,  # type: ignore[arg-type]
    )


def environment_stream_spec(env: Any, tool: str, call_id: str) -> StreamSpec | None:
    """The spec a call of the DECLARED tool *tool* of *env* (an ``EnvironmentRuntime``) carries,
    or None: the exec tool, the built-ins and a tool with its flag off never stream."""
    declared = env.tools.get(tool)
    if declared is None or not declared.live_view:
        return None
    return StreamSpec(
        call_id=call_id,
        max_fps=env.stream_max_fps,
        max_frame_bytes=env.stream_max_frame_bytes,
        kinds=["frame", "text"],
    )


@dataclass
class LiveCall:
    """One environment call that may stream: its spec, whose it is, and (after the exec) what the
    runner counted."""

    spec: StreamSpec | None
    user_id: UUID
    summary: StreamSummary | None = None


# --- the access handle --------------------------------------------------------------------


class HandleError(Exception):
    """The handle is forged, malformed, of another version or expired."""


@dataclass(frozen=True)
class Handle:
    """What a verified handle says. ``kind`` ``call``: the call is in *sandbox_id* on *runner_id*
    (a chat or automation call, minted when the call started). ``service``: Try it, minted before
    the call; *sandbox_id* is then the SERVICE id and the relay finds the service's live
    container itself. ``conversation_id`` None for Try it."""

    kind: HandleKind
    user_id: UUID
    conversation_id: UUID | None
    runner_id: UUID | None
    sandbox_id: str
    call_id: str
    expires_at: float


def _key() -> bytes:
    secret = env_str(ENV_WEB_SESSION_SIGNING_KEY, DEFAULT_WEB_SESSION_SIGNING_KEY)
    return hmac.new(secret.encode(), LIVE_VIEW_HANDLE_KEY_LABEL, hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


_B64URL = re.compile(r"[A-Za-z0-9_-]+")


def _unb64(text: str) -> bytes:
    """Strict base64url without padding: the one form ``_b64`` writes. Padding, characters
    outside the alphabet and non-zero trailing bits are refused (``binascii.Error``), so a
    handle has exactly one spelling."""
    if not text or not _B64URL.fullmatch(text) or len(text) % 4 == 1:
        raise binascii.Error("not canonical base64url")
    data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if _b64(data) != text:  # trailing bits that decode away
        raise binascii.Error("not canonical base64url")
    return data


def mint_handle(handle: Handle) -> str:
    body = {
        "v": LIVE_VIEW_HANDLE_VERSION,
        "t": handle.kind,
        "u": str(handle.user_id),
        "c": str(handle.conversation_id) if handle.conversation_id else None,
        "r": str(handle.runner_id) if handle.runner_id else None,
        "s": handle.sandbox_id,
        "k": handle.call_id,
        "e": int(handle.expires_at),
    }
    payload = _b64(json.dumps(body, separators=(",", ":"), sort_keys=True).encode())
    return f"{payload}.{_b64(hmac.new(_key(), payload.encode(), hashlib.sha256).digest())}"


def read_handle(token: str, *, now: float | None = None) -> Handle:
    """The verified handle, or ``HandleError``. The signature is compared in constant time."""
    try:
        payload, signature = token.split(".")
        expected = hmac.new(_key(), payload.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(_unb64(signature), expected):
            raise HandleError("the live view handle is not valid")
        body = json.loads(_unb64(payload))
        if body.get("v") != LIVE_VIEW_HANDLE_VERSION or body.get("t") not in ("call", "service"):
            raise HandleError("the live view handle is not valid")
        handle = Handle(
            kind=body["t"],
            user_id=UUID(body["u"]),
            conversation_id=UUID(body["c"]) if body.get("c") else None,
            runner_id=UUID(body["r"]) if body.get("r") else None,
            sandbox_id=str(body["s"]),
            call_id=str(body["k"]),
            expires_at=float(body["e"]),
        )
    except HandleError:
        raise
    except (ValueError, KeyError, TypeError, binascii.Error, json.JSONDecodeError) as exc:
        raise HandleError("the live view handle is not valid") from exc
    if (time.time() if now is None else now) >= handle.expires_at:
        raise HandleError("the live view has ended")
    return handle


def handle_expiry(
    call_timeout_seconds: float, *, now: float | None = None, daemon_wait_seconds: float = 0.0
) -> float:
    """When a call's handle stops being honoured: the call's own timeout, a margin, and (for a
    command that may first wait for its workspace's daemons) the time it may wait."""
    return (
        (time.time() if now is None else now)
        + call_timeout_seconds
        + daemon_wait_seconds
        + (LIVE_VIEW_HANDLE_MARGIN_SECONDS)
    )


# --- announcing the view -------------------------------------------------------------------

#: ``async (frame: dict) -> None``: the turn's frame sender. None (an automation run, Try it)
#: means there is no viewer to tell.
FrameSender = Callable[[dict[str, Any]], Awaitable[None]]


def tool_live_frame(
    *,
    handle: str,
    call_id: str,
    tool: str,
    server_id: UUID,
    server_kind: Literal["service", "environment"],
    max_fps: int,
    kinds: list[str],
) -> dict[str, Any]:
    """The small ``tool_live`` frame: ids, the tool's name and the access handle. No frame data."""
    return {
        "type": "tool_live",
        "call_id": call_id,
        "tool": tool,
        "server_id": str(server_id),
        "server_kind": server_kind,
        "max_fps": max_fps,
        "kinds": kinds,
        "handle": handle,
    }


# --- what a call leaves behind --------------------------------------------------------------

_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def kept_frame(tool: str, summary: StreamSummary | None) -> DeliveredFile | None:
    """The call's last frame as a file (``live-view-<tool>.jpg``), or None when none came. The
    bytes are what the tool sent: CollHive does not look inside (the runner checked the JPEG
    magic bytes and the size)."""
    if summary is None or not summary.last_frame:
        return None
    try:
        data = base64.b64decode(summary.last_frame, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not data:
        return None
    label = _NAME_UNSAFE.sub("-", tool).strip("-.")[:LIVE_VIEW_FILE_NAME_MAX_CHARS] or "tool"
    return DeliveredFile(name=f"live-view-{label}.jpg", media_type="image/jpeg", data=data)


def trace_counts(summary: StreamSummary | None, kept: DeliveredFile | None) -> dict[str, Any]:
    """What the call's trace row keeps of its live view: counts, never a caption or an image.
    ``kept_frame`` names the file by name and size (the attachment of the answer)."""
    if summary is None:
        return {}
    counts: dict[str, Any] = {
        "channel": summary.channel,
        "frames_sent": summary.frames_sent,
        "frames_dropped": summary.frames_dropped,
        "texts_sent": summary.texts_sent,
        "texts_dropped": summary.texts_dropped,
        "bytes": summary.bytes,
        "duration_seconds": round(summary.duration_seconds, 3),
    }
    if kept is not None:
        counts["kept_frame"] = {"name": kept.name, "size": kept.size}
    return counts


async def announce(
    *,
    spec: StreamSpec,
    tool: str,
    server_id: UUID,
    server_kind: Literal["service", "environment"],
    user_id: UUID,
    runner_id: UUID | None,
    sandbox_id: str,
    timeout_seconds: float,
    daemon_wait_seconds: float = 0.0,
) -> bool:
    """Tell the employee's chat that this call may show a live view: one ``tool_live`` frame on
    the turn's channel, sent by the turn's own frame sender (``environment_status_cb``, so it
    reaches the owner's channel only, over the bus when the turn runs elsewhere). No sender (an
    automation run, Try it, a call outside a turn) or no conversation: nobody to tell, and the
    call goes on - frames are then dropped at the source for want of a viewer. Never raises."""
    send = environment_status_cb.get()
    owner = turn_session_owner.get()
    if send is None or owner is None or owner.conversation_id is None:
        return False
    handle = mint_handle(
        Handle(
            kind="call",
            user_id=user_id,
            conversation_id=owner.conversation_id,
            runner_id=runner_id,
            sandbox_id=sandbox_id,
            call_id=spec.call_id,
            expires_at=handle_expiry(timeout_seconds, daemon_wait_seconds=daemon_wait_seconds),
        )
    )
    try:
        await send(
            tool_live_frame(
                handle=handle,
                call_id=spec.call_id,
                tool=tool,
                server_id=server_id,
                server_kind=server_kind,
                max_fps=spec.max_fps,
                kinds=list(spec.kinds),
            )
        )
    except Exception:  # noqa: BLE001 - a courtesy frame never fails the call
        logger.warning("could not send a tool_live frame", exc_info=True)
        return False
    return True


def settle(
    tool: str, summary: StreamSummary | None, *, keep: bool
) -> tuple[DeliveredFile | None, dict[str, Any]]:
    """The end of a streaming call: its last frame kept with the answer (*keep*: into the turn's
    or the automation step's collector, with an allowance of its own; the caller that keeps
    nothing, Try it, reads the file back) and the counts for the trace row. The model's tool
    result is never touched here."""
    frame = kept_frame(tool, summary)
    stored: DeliveredFile | None = None
    if frame is not None and keep:
        collector = turn_output_collector.get()
        if collector is not None and collector.keep_live_frame(frame):
            stored = frame
    return (stored if keep else frame), trace_counts(summary, stored if keep else frame)
