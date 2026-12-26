"""The relay of a live view: from the runner that holds a call's frames to the employee's browser.

``open_view`` is called by any web process (the call may run on another process or even another
host: nothing about it is in memory here). The access handle in the request (see
``backend.environments.live_view``) names the owner, the runner, the sandbox and the call, signed
by the backend; it is checked, the caller must be its user (and, for a chat call, still own the
conversation), and the runner's ``GET /sandboxes/{id}/calls/{call_id}/stream`` is opened. "In
flight" is the runner's own answer: its 404 once the call has ended.

``view_parts`` then re-frames what the runner sends: only whole, well-formed JPEG and text parts
pass (anything else ends the view), and a client that reads slower than the call writes gets the
latest frame and the latest line, never a queue: older ones are dropped, memory is one frame and
one line. Nothing is audited per frame.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from uuid import UUID

from sqlalchemy import select

from backend.constants import (
    LIVE_VIEW_OPEN_POLL_SECONDS,
    LIVE_VIEW_OPEN_WAIT_SECONDS,
    LIVE_VIEW_PART_MAX_BYTES,
    LIVE_VIEW_RELAYS_MAX,
    LIVE_VIEW_RELAYS_PER_USER_MAX,
    STREAM_MULTIPART_BOUNDARY,
    STREAM_TEXT_MAX_CHARS,
)
from backend.db.models.conversations import Conversation
from backend.environments.live_view import Handle, HandleError, read_handle
from backend.sandbox_runner.client import (
    OpenedStream,
    SandboxGoneClientError,
    SandboxRunnerError,
    SandboxRunnerRequestError,
)
from backend.services import sandbox_runners as runners
from backend.services import service_containers
from backend.services._session import session
from backend.services.errors import NotFoundError

logger = logging.getLogger(__name__)

MULTIPART_TYPE = f"multipart/x-mixed-replace; boundary={STREAM_MULTIPART_BOUNDARY}"
STREAM_FULL_CODE = "stream_viewers_full"
STREAM_ENDED_CODE = "stream_ended"
_JPEG_MAGIC = b"\xff\xd8\xff"
_ENDED = "The live view has ended."

#: The relays this process serves now (each holds one connection to a runner).
_open_relays = 0
#: ... and each user's share of them.
_user_relays: dict[UUID, int] = {}


def _reserve(user_id: UUID) -> None:
    """Take a relay slot for *user_id* or raise ``ViewersFullError``. Synchronous (no await
    between the check and the increment), so concurrent opens cannot together pass a cap."""
    global _open_relays
    if _open_relays >= LIVE_VIEW_RELAYS_MAX:
        raise ViewersFullError
    if _user_relays.get(user_id, 0) >= LIVE_VIEW_RELAYS_PER_USER_MAX:
        raise ViewersFullError
    _open_relays += 1
    _user_relays[user_id] = _user_relays.get(user_id, 0) + 1


def _release(user_id: UUID) -> None:
    global _open_relays
    _open_relays = max(_open_relays - 1, 0)
    left = _user_relays.get(user_id, 0) - 1
    if left > 0:
        _user_relays[user_id] = left
    else:
        _user_relays.pop(user_id, None)


class StreamEndedError(Exception):
    """The call is over (the runner's 410): nothing to wait for, nothing to retry."""


class ViewersFullError(Exception):
    """The call has all the viewers it takes, or this process serves all it can."""


async def _owns_conversation(user_id: UUID, conversation_id: UUID) -> bool:
    async with session() as db:
        owner = (
            await db.execute(select(Conversation.user_id).where(Conversation.id == conversation_id))
        ).scalar_one_or_none()
    return owner == user_id


async def _open_on(runner_id: UUID | None, sandbox_id: str, call_id: str) -> OpenedStream | None:
    """The stream of the call on this runner's sandbox, None when it is not in flight there."""
    try:
        client = await runners.client_for_recorded(runner_id, allow_disabled=True)
        return await client.open_stream(sandbox_id, call_id)
    except SandboxGoneClientError as exc:
        raise StreamEndedError from exc
    except SandboxRunnerRequestError as exc:
        if exc.status_code == 404:
            return None
        if exc.status_code == 409:
            raise ViewersFullError from exc
        raise
    except SandboxRunnerError as exc:
        logger.info("a live view could not be opened: %s", type(exc).__name__)
        return None


async def verified_handle(token: str, caller_id: UUID) -> Handle:
    """The handle, when it is genuine, unexpired and the caller's own (another user's, forged or
    expired handle: ``NotFoundError``/``ForbiddenError``; the reason is never more than that)."""
    try:
        handle = read_handle(token)
    except HandleError as exc:
        raise NotFoundError(_ENDED) from exc
    if handle.user_id != caller_id:
        # Never says whether the call exists.
        raise NotFoundError(_ENDED)
    if handle.conversation_id is not None and not await _owns_conversation(
        caller_id, handle.conversation_id
    ):
        raise NotFoundError(_ENDED)
    return handle


async def _find_stream(handle: Handle) -> OpenedStream | None:
    """One look for the call's stream on the runner (any live container, for Try it)."""
    if handle.kind == "call":
        return await _open_on(handle.runner_id, handle.sandbox_id, handle.call_id)
    # Try it: the handle was minted before the call, so it names the service; the call runs
    # in one of the service's live containers.
    try:
        service_id = UUID(handle.sandbox_id)
    except ValueError as exc:
        raise NotFoundError(_ENDED) from exc
    async with session() as db:
        containers = await service_containers.live_for_service(db, service_id)
    for container in containers:
        if container.sandbox_id is None:
            continue
        opened = await _open_on(container.runner_id, container.sandbox_id, handle.call_id)
        if opened is not None:
            return opened
    return None


async def open_view(
    token: str,
    caller_id: UUID,
    *,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    wait_seconds: float | None = None,
    poll_seconds: float | None = None,
) -> tuple[OpenedStream, Handle]:
    """Open the view the *token* names for *caller_id*. ``NotFoundError`` for a handle that is
    not valid, not the caller's, or a call that is not in flight; ``StreamEndedError`` as soon as
    the runner says the call is over (it stops the wait at once); ``ViewersFullError`` when the
    call or this process has all the viewers it takes.

    The announcement reaches the browser before the runner has started the call's relay, so a
    stream that is not there YET is waited for: while the handle is unexpired the runner is
    asked every *poll_seconds* for up to *wait_seconds* (defaults: the two constants), holding
    the reserved slot, and the wait ends at once when the client has gone (*is_disconnected*)."""
    handle = await verified_handle(token, caller_id)
    wait = LIVE_VIEW_OPEN_WAIT_SECONDS if wait_seconds is None else wait_seconds
    poll = LIVE_VIEW_OPEN_POLL_SECONDS if poll_seconds is None else poll_seconds
    _reserve(handle.user_id)  # before any await on the runner; released on every failure
    try:
        give_up = time.monotonic() + wait
        while True:
            opened = await _find_stream(handle)
            if opened is not None:
                return opened, handle
            if (
                time.monotonic() + poll >= give_up
                or time.time() + poll >= handle.expires_at
                or (is_disconnected is not None and await is_disconnected())
            ):
                raise NotFoundError(_ENDED)
            await asyncio.sleep(poll)
    except BaseException:
        _release(handle.user_id)
        raise


def multipart_part(content_type: str, data: bytes) -> bytes:
    head = (
        f"--{STREAM_MULTIPART_BOUNDARY}\r\nContent-Type: {content_type}\r\n"
        f"Content-Length: {len(data)}\r\n\r\n"
    )
    return head.encode("ascii") + data + b"\r\n"


class _PartError(Exception):
    pass


class PartReader:
    """The runner's multipart body in arbitrary pieces, as whole parts: ``(kind, bytes)`` with
    kind ``frame`` or ``text``, or ``None`` at the closing delimiter. A part that is not one of
    the two types, is over its size, lacks a length or (for a frame) is not a JPEG is an error."""

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._done = False

    def feed(self, data: bytes) -> list[tuple[str, bytes] | None]:
        if self._done:
            return []
        self._buffer.extend(data)
        out: list[tuple[str, bytes] | None] = []
        while True:
            part = self._next()
            if part is _NEED_MORE:
                return out
            out.append(part)  # type: ignore[arg-type]
            if part is None:
                self._done = True
                return out

    def _next(self) -> object:
        buffer = self._buffer
        delimiter = f"--{STREAM_MULTIPART_BOUNDARY}".encode()
        closing = f"--{STREAM_MULTIPART_BOUNDARY}--".encode()
        if bytes(buffer[: len(closing)]) == closing:
            return None
        end = buffer.find(b"\r\n\r\n", 0, 1024)
        if end == -1:
            if len(buffer) > 1024:
                raise _PartError("a part header is too long")
            return _NEED_MORE
        head = bytes(buffer[:end]).decode("ascii", "replace")
        lines = head.split("\r\n")
        if lines[0] == f"--{STREAM_MULTIPART_BOUNDARY}--":
            return None
        if lines[0] != delimiter.decode():
            raise _PartError("a part does not start with the boundary")
        headers = {}
        for line in lines[1:]:
            name, _sep, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        content_type = headers.get("content-type", "")
        length_text = headers.get("content-length", "")
        if not length_text.isdigit() or len(length_text) > 9:
            raise _PartError("a part has no length")
        length = int(length_text)
        if content_type == "image/jpeg":
            kind, limit = "frame", LIVE_VIEW_PART_MAX_BYTES
        elif content_type.startswith("text/plain"):
            kind, limit = "text", STREAM_TEXT_MAX_CHARS * 4
        else:
            raise _PartError("a part has an unknown type")
        if length > limit:
            raise _PartError("a part is over its size")
        total = end + 4 + length + 2
        if len(buffer) < total:
            return _NEED_MORE
        body = bytes(buffer[end + 4 : end + 4 + length])
        del buffer[:total]
        if kind == "frame" and not body.startswith(_JPEG_MAGIC):
            raise _PartError("a frame is not a JPEG")
        if kind == "text":
            body = body.decode("utf-8", "replace")[:STREAM_TEXT_MAX_CHARS].encode()
        return (kind, body)


_NEED_MORE = object()


async def view_parts(
    opened: OpenedStream, handle: Handle, *, clock=time.monotonic
) -> AsyncIterator[bytes]:
    """The body served to the client. A reader task takes the runner's parts into one slot each
    (the latest frame and the latest line); this generator sends whatever is new, so a client
    slower than the call loses the older ones and nothing queues. Ends when the runner's stream
    does (the call ended), at the handle's expiry, or when the client goes away (the generator
    is closed: the runner's viewer is released)."""
    latest: dict[str, bytes] = {}
    changed = asyncio.Event()
    finished = asyncio.Event()

    async def read() -> None:
        reader = PartReader()
        try:
            async for chunk in opened.chunks():
                for part in reader.feed(chunk):
                    if part is None:
                        return
                    latest[part[0]] = part[1]
                    changed.set()
        except (_PartError, SandboxRunnerError, OSError) as exc:
            logger.info("a live view ended: %s", type(exc).__name__)
        except Exception:  # noqa: BLE001 - the end of a view is never an error for the server
            logger.info("a live view stream failed", exc_info=True)
        finally:
            finished.set()
            changed.set()

    task = asyncio.ensure_future(read())
    deadline = handle.expires_at
    try:
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(changed.wait(), timeout=min(remaining, 15.0))
            except TimeoutError:
                continue
            changed.clear()
            for kind in ("frame", "text"):
                data = latest.pop(kind, None)
                if data is not None:
                    yield multipart_part(
                        "image/jpeg" if kind == "frame" else "text/plain; charset=utf-8", data
                    )
            if finished.is_set() and not latest:
                break
        yield f"--{STREAM_MULTIPART_BOUNDARY}--\r\n".encode("ascii")
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        with contextlib.suppress(Exception):
            await opened.aclose()
        _release(handle.user_id)


__all__ = [
    "MULTIPART_TYPE",
    "STREAM_FULL_CODE",
    "PartReader",
    "ViewersFullError",
    "open_view",
    "verified_handle",
    "view_parts",
]
