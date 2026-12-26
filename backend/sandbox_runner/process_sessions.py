"""The runner's process sessions: a long-lived program in a service
sandbox, reached by an opaque key.

A call that names a *session* is not run in a fresh process: the runner keeps ONE process
open per key and sends it the call's document as one line on stdin, one request at a time,
reading one line back (the same document a fresh process writes last on stdout). What
the program is and what it speaks is the caller's business - the runner reads no field of
the document - so the primitive carries a stdio MCP server's bridge today and could carry a
code shim's serve mode or a workspace's per-conversation process later.

**Isolation.** A session runs under a uid LEASED FOR ITS WHOLE LIFE from the runner's one
call uid pool (the same pool, the same first-use cleanup, the same `prlimit` limits and a
private `TMPDIR` as a call), so no other call or session of the runner shares it. The key is
the caller's: the runner never merges two keys and never serves a key's process to another.

**Capacity.** A session holds one of its container's call slots (`ServiceCallBook`) from its
start to its end, so the sum of the per-process memory shares `service_call_memory_bytes`
hands out can never exceed the container's memory - the memory check holds as it does for
concurrent calls. A new session in a full container ends the session idle longest; one that is
running a request is never interrupted, and when every session is busy the caller gets the
usual 409 `busy`.

**Ends.** Idle past `idle_seconds`, older than `max_lifetime_seconds`, a call timeout (the
process is killed: it may be mid-answer), the process exiting, the output bound, an explicit
end, eviction, and the container going. Every end kills the uid's processes, removes its
files (its `TMPDIR` included) and hands the uid back (`SandboxService._finish_call`, the same
cleanup a call gets); a uid that cannot be cleaned is quarantined as always.

**Order.** The requests of one session run one at a time (a per-session lock, waited for at
most the request's own timeout, then `busy`); a request that is cancelled mid-exchange ends
the session, since the next line read could be the cancelled request's answer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic_ai.workspaces import WorkspaceUnavailableError

from backend.constants import (
    SERVICE_CALL_OUTPUT_MAX_BYTES,
    SERVICE_CALL_STDERR_MAX_BYTES,
    STREAM_RESTART_SECONDS,
)
from backend.sandbox_runner.docker_backend import ChannelOutputLimitError, ProcessChannel
from backend.sandbox_runner.schemas import (
    BUSY_CODE,
    SESSION_BUSY_CODE,
    CallRequest,
    CallResponse,
    SessionInfo,
    StreamSummary,
)
from backend.sandbox_runner.service_calls import build_call_argv, proxy_env_of
from backend.sandbox_runner.service_data import data_readonly_mounted, has_service_data
from backend.sandbox_runner.stream_hub import (
    RelayOpener,
    StreamPump,
    payload_stream,
    stream_directory,
    stream_env,
)

if TYPE_CHECKING:
    from backend.sandbox_runner.sandboxes import SandboxService

logger = logging.getLogger(__name__)

SESSION_UNSUPPORTED_CODE = "session_unsupported"


@dataclass(eq=False)
class ProcessSession:
    key: str
    sandbox_id: str
    runtime: str
    meta: dict[str, str]
    idle_seconds: int
    max_lifetime_seconds: int
    summary: Mapping[str, Any]
    created_at: float
    last_used_at: float
    started_at: float | None = None
    requests: int = 0
    uid: int | None = None
    channel: ProcessChannel | None = None
    # The live-view channel of the process, made when its first request asked to stream; None
    # for a process started without one (its requests then stream nothing).
    pump: StreamPump | None = None
    # How to start that channel's relay again (a closed channel comes back for a later request,
    # at the same directory: the process's environment names it), and when it last started.
    stream_open: RelayOpener | None = None
    stream_started_at: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Requests holding or waiting for this session (a session with any is never evicted).
    users: int = 0
    ended: bool = False
    # Ends when the request in flight finishes (an explicit end, or the lifetime, met while
    # busy): a running request is never interrupted.
    end_after: bool = False

    @property
    def busy(self) -> bool:
        return self.users > 0

    def idle_over(self, now: float) -> bool:
        return now - self.last_used_at >= self.idle_seconds

    def lifetime_over(self, now: float) -> bool:
        return self.started_at is not None and now - self.started_at >= self.max_lifetime_seconds


class SessionBook:
    """The live sessions of this runner, by sandbox and key (in memory, like the lease book)."""

    def __init__(self) -> None:
        self._by_sandbox: dict[str, dict[str, ProcessSession]] = {}

    def get(self, sandbox_id: str, key: str) -> ProcessSession | None:
        return self._by_sandbox.get(sandbox_id, {}).get(key)

    def add(self, session: ProcessSession) -> None:
        self._by_sandbox.setdefault(session.sandbox_id, {})[session.key] = session

    def remove(self, session: ProcessSession) -> None:
        sessions = self._by_sandbox.get(session.sandbox_id)
        if sessions is not None and sessions.get(session.key) is session:
            del sessions[session.key]
            if not sessions:
                del self._by_sandbox[session.sandbox_id]

    def of(self, sandbox_id: str) -> list[ProcessSession]:
        return list(self._by_sandbox.get(sandbox_id, {}).values())

    def all(self) -> list[ProcessSession]:
        return [s for sessions in self._by_sandbox.values() for s in sessions.values()]

    def pop_sandbox(self, sandbox_id: str) -> list[ProcessSession]:
        return list(self._by_sandbox.pop(sandbox_id, {}).values())

    def eviction_victim(self, sandbox_id: str) -> ProcessSession | None:
        """The session idle longest of the sandbox that is not running or awaiting a
        request; None when every one is busy."""
        idle = [s for s in self.of(sandbox_id) if not s.busy and not s.ended]
        return min(idle, key=lambda s: s.last_used_at, default=None)


def _busy(message: str, code: str = BUSY_CODE) -> Exception:
    from backend.sandbox_runner.sandboxes import SandboxRequestError

    return SandboxRequestError(409, {"code": code, "message": message})


class SessionManager:
    """The runner's session logic. It uses the service's collaborators (the uid pool, the call
    book, the cleanup, the Docker backend) and never imports MCP or any program's protocol."""

    def __init__(
        self,
        service: SandboxService,
        *,
        commands: Mapping[str, tuple[str, ...]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._service = service
        self._commands = commands
        self._clock = clock
        self.book = SessionBook()
        self._admission: dict[str, asyncio.Lock] = {}

    def _admission_lock(self, sandbox_id: str) -> asyncio.Lock:
        return self._admission.setdefault(sandbox_id, asyncio.Lock())

    # -- the call --

    async def call(
        self,
        sandbox_id: str,
        summary: Mapping[str, Any],
        request: CallRequest,
        *,
        limit: int,
        data_bytes: int,
        nproc: int,
        proxychains: bool,
    ) -> CallResponse:
        from backend.sandbox_runner.sandboxes import SandboxRequestError

        spec = request.session
        assert spec is not None
        if request.runtime not in self._commands:
            raise SandboxRequestError(
                422,
                {
                    "code": SESSION_UNSUPPORTED_CODE,
                    "message": f"the {request.runtime} runtime has no process session",
                },
            )
        started = time.monotonic()
        for _attempt in range(3):
            session = await self._admit(sandbox_id, summary, request, limit)
            try:
                try:
                    async with asyncio.timeout(request.timeout_seconds):
                        await session.lock.acquire()
                except TimeoutError:
                    raise _busy(
                        "the session is still running its previous request", SESSION_BUSY_CODE
                    ) from None
                try:
                    if session.ended:
                        continue  # ended while this request waited its turn: a fresh one
                    response = await self._request(
                        session,
                        request,
                        started,
                        data_bytes=data_bytes,
                        nproc=nproc,
                        proxychains=proxychains,
                    )
                    if response is not None:
                        return response
                    # The process was found dead or past its window before this request
                    # was sent: nothing ran, so a fresh session takes it.
                finally:
                    session.lock.release()
            finally:
                session.users -= 1
                if session.users == 0 and session.end_after and not session.ended:
                    await asyncio.shield(self._end(session))
        raise _busy("the session could not be started")

    async def _admit(
        self, sandbox_id: str, summary: Mapping[str, Any], request: CallRequest, limit: int
    ) -> ProcessSession:
        """The session of the request's key, made (and a slot taken for it, evicting the
        session idle longest when the container is full) when there is none. Its `users`
        count is raised before this returns, so no eviction can pick it."""
        spec = request.session
        assert spec is not None
        async with self._admission_lock(sandbox_id):
            session = self.book.get(sandbox_id, spec.key)
            if session is not None and not session.ended:
                # The service's settings are live: a session follows its current values, and
                # `_request` judges its expiry against them before reusing it.
                session.idle_seconds = spec.idle_seconds
                session.max_lifetime_seconds = spec.max_lifetime_seconds
                session.meta = dict(spec.meta)
                session.users += 1
                return session
            calls = self._service.calls
            if not calls.reserve(sandbox_id, limit):
                victim = self.book.eviction_victim(sandbox_id)
                if victim is None:
                    raise _busy("the service is already running its sessions limit")
                await asyncio.shield(self._end(victim))
                if not calls.reserve(sandbox_id, limit):
                    raise _busy("the service is already running its sessions limit")
            now = self._clock()
            session = ProcessSession(
                key=spec.key,
                sandbox_id=sandbox_id,
                runtime=request.runtime,
                meta=dict(spec.meta),
                idle_seconds=spec.idle_seconds,
                max_lifetime_seconds=spec.max_lifetime_seconds,
                summary=summary,
                created_at=now,
                last_used_at=now,
                users=1,
            )
            self.book.add(session)
            return session

    async def _request(
        self,
        session: ProcessSession,
        request: CallRequest,
        started: float,
        *,
        data_bytes: int,
        nproc: int,
        proxychains: bool,
    ) -> CallResponse | None:
        """One request on a locked, live session. None: the session was dead or past its
        window and has been ended, nothing was sent."""
        service = self._service
        now = self._clock()
        if session.channel is not None and (
            session.channel.closed
            # Output written while no request was in flight: the next line read would be
            # taken for this request's answer. A protocol break (or a flood): not reused.
            or session.channel.unread_bytes > 0
            or session.idle_over(now)
            or session.lifetime_over(now)
        ):
            await asyncio.shield(self._end(session))
            return None
        reused = session.channel is not None
        if session.channel is None:
            early = await self._start(
                session,
                request,
                started,
                data_bytes=data_bytes,
                nproc=nproc,
                proxychains=proxychains,
            )
            if early is not None:
                return early
        channel = session.channel
        assert channel is not None
        # This request's window on the process's channel: opened now and closed when the request
        # ends, so what the process writes between requests (or for an earlier one) is dropped.
        # The shim learns the window and limits from the document, since its environment was
        # fixed when it started.
        document = request.payload
        window = None
        if request.stream is not None and session.pump is not None and session.pump.broken:
            # The channel was closed (a flood, or bad data): a fresh relay for this request, at
            # most once in STREAM_RESTART_SECONDS, so one bad moment does not end the live view
            # of the session for good.
            if (
                session.stream_open is not None
                and time.monotonic() - session.stream_started_at >= STREAM_RESTART_SECONDS
            ):
                session.stream_started_at = time.monotonic()
                try:
                    await session.pump.restart(session.stream_open)
                except WorkspaceUnavailableError:
                    return await self._sandbox_lost(session, started)
                except Exception:  # noqa: BLE001 - a channel never fails a request
                    logger.warning("the stream channel could not be restarted", exc_info=True)
        if request.stream is not None and session.pump is not None and session.pump.alive:
            window = session.pump.open_window(request.stream)
            if window is not None:
                document = {
                    **request.payload,
                    "stream": payload_stream(request.stream, session.pump.window_id),
                }
        payload = json.dumps(document, separators=(",", ":")).encode()
        service.book.renew(session.sandbox_id)
        outcome = "completed"
        line: bytes | None = None
        try:
            try:
                async with asyncio.timeout(request.timeout_seconds):
                    await channel.send_line(payload)
                    line = await channel.read_line()
            except TimeoutError:
                outcome = "timeout"
            except ChannelOutputLimitError:
                outcome = "output_limit"
            except ConnectionError:
                line = None  # it closed before taking the request: reported as it exiting
            except WorkspaceUnavailableError:
                return await self._sandbox_lost(session, started)
        except BaseException:
            # Cancelled mid-exchange (or anything unexpected): the next line read could be
            # this request's answer, so the process must not be reused.
            await asyncio.shield(self._end(session))
            raise
        stream_summary: StreamSummary | None = None
        if request.stream is not None:
            service.streams.note_ended(session.sandbox_id, request.stream.call_id)
            stream_summary = StreamSummary(channel="unavailable")
            if window is not None and session.pump is not None:
                try:
                    stream_summary = await session.pump.close_window() or stream_summary
                except WorkspaceUnavailableError:
                    return await self._sandbox_lost(session, started)
        stderr = channel.stderr_tail()[-SERVICE_CALL_STDERR_MAX_BYTES:]
        exit_code: int | None = None
        stdout = ""
        end = outcome != "completed"
        if outcome == "completed":
            if line is None:
                end = True
                exit_code = await channel.exit_code()
            else:
                stdout = line.decode("utf-8", errors="replace")
                # More than the one answer line: the answer is returned (it was framed), but
                # the process broke the protocol, so the session ends with this request.
                end = channel.unread_bytes > 0
        session.requests += 1
        session.last_used_at = self._clock()
        if end or session.end_after or session.lifetime_over(self._clock()):
            await asyncio.shield(self._end(session))
            ended = True
        else:
            service.book.renew(session.sandbox_id)
            ended = False
        return CallResponse(
            outcome=outcome,  # type: ignore[arg-type]
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_seconds=time.monotonic() - started,
            session_reused=reused,
            session_ended=ended,
            stream=stream_summary,
        )

    async def _start(
        self,
        session: ProcessSession,
        request: CallRequest,
        started: float,
        *,
        data_bytes: int,
        nproc: int,
        proxychains: bool,
    ) -> CallResponse | None:
        """Lease a clean uid and start the process. A response only when that destroyed the
        sandbox; `busy` when no clean uid is free."""
        service = self._service
        backend = service._backend(session.sandbox_id)
        try:
            uid, destroyed = await service._clean_uid(backend, session.sandbox_id, session.summary)
            if destroyed is not None:
                await asyncio.shield(self._discard(session))
                destroyed.session_reused = False
                destroyed.session_ended = True
                return destroyed
            if uid is None:
                await service._live(session.sandbox_id)  # gone -> 410
                raise _busy("no clean call identity is free")
            session.uid = uid
            data_dir = has_service_data(session.summary)
            data_readonly = data_dir and data_readonly_mounted(session.summary)
            argv = build_call_argv(
                request.runtime,
                proxychains=proxychains,
                proxy_env=proxy_env_of(session.summary),
                run_commands=self._commands,
                nproc=nproc,
                data_bytes=data_bytes,
                data_dir=data_dir,
            )
            channel_env: dict[str, str] = {}
            if request.stream is not None:
                # A process that may stream gets its channel at its start (its environment
                # cannot change later): one relay for its whole life.
                directory = stream_directory(str(uid))
                pump = StreamPump(service.streams, session.sandbox_id)

                def open_relay(on_data, on_eof, *, user=f"{uid}:{uid}", directory=directory):
                    return backend.open_stream_relay(
                        user=user, directory=directory, on_data=on_data, on_eof=on_eof
                    )

                if await pump.start(open_relay):
                    session.pump = pump
                    session.stream_open = open_relay
                    session.stream_started_at = time.monotonic()
                    channel_env = stream_env(request.stream, directory)
            extra = {"stream_env": channel_env} if channel_env else {}
            session.channel = await backend.open_process(
                argv,
                uid=uid,
                max_line_bytes=SERVICE_CALL_OUTPUT_MAX_BYTES,
                data_dir=data_dir,
                data_readonly=data_readonly,
                **extra,
            )
            session.started_at = self._clock()
            return None
        except WorkspaceUnavailableError:
            return await self._sandbox_lost(session, started)
        except BaseException:
            await asyncio.shield(self._end(session))
            raise

    async def _sandbox_lost(self, session: ProcessSession, started: float) -> CallResponse:
        """The sandbox went away under the request: it may have partly run."""
        service = self._service
        session.ended = True
        self.book.remove(session)
        if session.pump is not None:
            session.pump.abandon()
            session.pump = None
        # Out of the book first, so `drop_sandbox` no longer sees this session: its uid goes
        # back here (the container's tmpfs went with it), as `_finish_call(gone=True)` does.
        if session.uid is not None:
            service.call_uids.release(session.uid)
        service._drop_call_state(session.sandbox_id)
        service.book.forget(session.sandbox_id)
        await service._close_network(session.summary)
        response = service._destroyed_response(time.monotonic() - started)
        response.session_reused = session.requests > 0
        response.session_ended = True
        return response

    # -- ending --

    async def _discard(self, session: ProcessSession) -> None:
        """Forget a session that never got a process (its slot goes back)."""
        if session.ended:
            return
        session.ended = True
        self.book.remove(session)
        await self._service._finish_call(
            session.sandbox_id, session.summary, session.uid, gone=False
        )

    async def _end(self, session: ProcessSession) -> None:
        """End *session*: let go of its stream, kill its uid's processes, remove its files,
        hand back the uid and the slot. Idempotent."""
        if session.ended:
            return
        session.ended = True
        self.book.remove(session)
        channel, session.channel = session.channel, None
        pump, session.pump = session.pump, None
        if pump is not None:
            pump.abandon()  # the uid cleanup below stops the relay itself
        try:
            if channel is not None:
                await channel.close()
        finally:
            await self._service._finish_call(
                session.sandbox_id, session.summary, session.uid, gone=False
            )
            self._service.book.renew(session.sandbox_id)

    # -- the admin's and the sweep's --

    def list(self, sandbox_id: str) -> list[SessionInfo]:
        return [
            SessionInfo(
                key=s.key,
                meta=dict(s.meta),
                started_at=s.started_at or s.created_at,
                last_used_at=s.last_used_at,
                busy=s.busy,
                requests=s.requests,
            )
            for s in self.book.of(sandbox_id)
            if not s.ended
        ]

    async def end(self, sandbox_id: str, key: str) -> bool:
        """End a session now, or after its running request when it is busy (never
        interrupting it). False when there is no such session."""
        session = self.book.get(sandbox_id, key)
        if session is None or session.ended:
            return False
        if session.busy:
            session.end_after = True
        else:
            await asyncio.shield(self._end(session))
        return True

    async def sweep(self) -> int:
        """End the sessions past their idle or lifetime window, or whose process has
        exited. A busy session past its lifetime ends when its request does."""
        ended = 0
        now = self._clock()
        for session in self.book.all():
            if session.ended:
                continue
            if session.busy:
                if session.lifetime_over(now):
                    session.end_after = True
                continue
            if (
                (session.channel is not None and session.channel.closed)
                # Output written while idle (up to the output cap sits unread): a protocol
                # break, so the session goes now rather than at its next request.
                or (session.channel is not None and session.channel.unread_bytes > 0)
                or session.idle_over(now)
                or session.lifetime_over(now)
            ):
                try:
                    await asyncio.shield(self._end(session))
                    ended += 1
                except Exception:  # noqa: BLE001 - one session must not stop the sweep
                    logger.warning("ending an expired session failed", exc_info=True)
        return ended

    async def end_all(self) -> None:
        """The runner is shutting down: end every idle session (a busy one is the
        caller's, cancelled with its request)."""
        for session in self.book.all():
            if not session.busy and not session.ended:
                try:
                    await asyncio.shield(self._end(session))
                except Exception:  # noqa: BLE001
                    logger.warning("ending a session at shutdown failed", exc_info=True)

    def drop_sandbox(self, sandbox_id: str) -> None:
        """The sandbox is gone, and with it every process in it: forget its sessions and hand
        their uids back (their files went with the container's tmpfs)."""
        for session in self.book.pop_sandbox(sandbox_id):
            session.ended = True
            channel, session.channel = session.channel, None
            if channel is not None:
                channel.abandon()
            pump, session.pump = session.pump, None
            if pump is not None:
                pump.abandon()
            if session.uid is not None:
                self._service.call_uids.release(session.uid)
        self._admission.pop(sandbox_id, None)
