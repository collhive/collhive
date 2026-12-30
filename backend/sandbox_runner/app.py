"""The sandbox runner's HTTP API.

A small CollHive API, never the Docker API: callers name sandboxes and
commands, the runner decides every container setting itself. Reached only
by the backend and the worker — on the same host over the dedicated
internal compose network (never published, no Caddy route), or over TLS
when remote. Every route requires `Authorization: Bearer
<SANDBOX_RUNNER_TOKEN>`, checked in constant time by an app-wide
dependency, so a route added later cannot forget it. There are no
docs/OpenAPI routes: this API is not part of the public schema
(`backend/export_openapi.py` exports `backend.main`'s app only).

Routes: `GET /healthz`; `POST /sandboxes` (environment_id,
definition_hash, session_id, idle_ttl, max_lifetime — nothing else);
`GET /sandboxes`; `POST /sandboxes/{id}/exec` (argv, timeout);
`POST /sandboxes/{id}/calls` (payload, timeout_seconds, runtime —
one call of a service's code as a per-call uid; 409 `busy` above the cap;
both it and `exec` take an optional `stream` spec and answer with a `stream` summary);
`GET /sandboxes/{id}/calls/{call_id}/stream` (the live view of a call in flight,
`multipart/x-mixed-replace`; 410 `stream_ended` for a call that is over, 404 for one it has not
seen);
`GET`/`PUT /sandboxes/{id}/files?path=` (raw bytes, under `/work`);
`GET /sandboxes/{id}/files/list?path=` (the regular files directly in
one directory under `/work`: name, size, mtime; no subdirectories, no
symlinks, bounded);
`GET /sandboxes/{id}/stats` and `GET /sandboxes/{id}/processes` (the admin's sandbox View page:
CPU, memory and workspace disk use; the
processes by program name only — never a command line or a path; neither
renews the lease, so looking at a sandbox never keeps it alive);
`POST /sandboxes/{id}/heartbeat`; `DELETE /sandboxes/{id}`;
`POST /images/build` (environment_id, image_hash, base_image, packages —
nothing else); `GET /images` (the `collhive-env/...` tags on the host);
`DELETE /service-data/{service_id}` (a deleted service's data volume);
`GET /egress/refusals` (the egress proxy's report of the host names a workspace's site allowlist
refused, as the proxy wrote it; empty when there is none);
`DELETE /images/{tag}`; `DELETE /environments/{environment_id}/images`
(every image of a deleted environment, by its `collhive.environment_id`
label). A sandbox that is gone answers 410 `{"detail":
"sandbox gone"}`; `POST /sandboxes` answers 404 when the environment's image
is not on the host (never built, or pruned), so the caller rebuilds. With
`internet_access` it answers 409 `egress_unavailable` when there
is no usable egress proxy and 409 `network_pool_exhausted` when no
per-sandbox subnet is free — never an open network.

`POST /images/build` is synchronous: it answers when the build has
finished (bounded by `ENVIRONMENT_BUILD_TIMEOUT_SECONDS`), with the outcome
and a bounded log tail; a failed build is a 200 with `outcome: "failed"`.
Why not a runner-side job: the job already lives in Postgres
(`environment_builds`, owned by the orchestrator loop, which heartbeats it
while it waits), and the runner has no database — a second job registry
here would live in memory, vanish on a restart and need its own polling
protocol, for no gain over one long request.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager, suppress
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

from backend.constants import (
    SANDBOX_LEASE_SWEEP_INTERVAL_SECONDS,
    SANDBOX_RUNNER_DISCONNECT_POLL_SECONDS,
    SANDBOX_RUNNER_MAX_CALL_BYTES,
    SANDBOX_RUNNER_MAX_JSON_BYTES,
    SANDBOX_RUNNER_MAX_UPLOAD_BYTES,
    SANDBOX_RUNNER_SHUTDOWN_SETTLE_SECONDS,
    SANDBOX_SESSION_SWEEP_INTERVAL_SECONDS,
    SERVICE_SESSION_KEY_PATTERN,
    STREAM_CALL_ID_PATTERN,
)
from backend.sandbox_runner.config import SandboxRunnerConfigError
from backend.sandbox_runner.docker_backend import DockerUnavailableError
from backend.sandbox_runner.sandboxes import (
    SandboxGoneError,
    SandboxRequestError,
    SandboxService,
)
from backend.sandbox_runner.schemas import (
    ID_PATTERN,
    BuildImageRequest,
    BuildImageResponse,
    CallRequest,
    CallResponse,
    CreateSandboxRequest,
    DaemonList,
    EgressRefusals,
    EnvironmentImagesRemoved,
    ExecCancelResponse,
    ExecRequest,
    ExecResponse,
    FileListResponse,
    HealthResponse,
    HeartbeatResponse,
    ImageList,
    ProcessList,
    ProtectedImagesRequest,
    RemovedResponse,
    SandboxInfo,
    SandboxList,
    SandboxStats,
    ServiceDataList,
    ServiceDataRemoved,
    SessionEnded,
    SessionList,
)
from backend.sandbox_runner.stream_hub import (
    MULTIPART_TYPE,
    STREAM_ENDED_CODE,
    STREAM_VIEWERS_FULL_CODE,
    stream_parts,
)

logger = logging.getLogger(__name__)

_BEARER_PREFIX = "bearer "
# A sandbox id is the container's full id: never a name or a prefix, so a
# request can only ever reach the exact container the runner created.
_SANDBOX_ID = r"^[a-f0-9]{64}$"


def _token_dependency(expected_token: str):
    expected = expected_token.encode()

    async def require_token(request: Request) -> None:
        header = request.headers.get("authorization", "")
        has_bearer = header.lower().startswith(_BEARER_PREFIX)
        presented = header[len(_BEARER_PREFIX) :] if has_bearer else ""
        # Constant time over the bytes; a missing header compares an empty
        # string, so both refusals take the same path and say the same thing.
        if not hmac.compare_digest(presented.strip().encode(), expected):
            logger.warning(
                "sandbox runner: refused a request without a valid bearer token (%s %s)",
                request.method,
                request.url.path,
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="unauthorized",
                headers={"WWW-Authenticate": "Bearer"},
            )

    return require_token


_FILES_PATH = re.compile(r"^/sandboxes/[^/]+/files$")
_CALLS_PATH = re.compile(r"^/sandboxes/[^/]+/calls$")


CLIENT_CLOSED_REQUEST = 499


async def cancel_when_disconnected[T](request: Request, work: Awaitable[T]) -> T:
    """Await *work*, but cancel it (answering 499 into the void) when the caller disconnects. The
    server keeps running a handler whose client has left, so the exec route watches for it."""
    task = asyncio.ensure_future(work)
    try:
        while True:
            done, _pending = await asyncio.wait(
                {task}, timeout=SANDBOX_RUNNER_DISCONNECT_POLL_SECONDS
            )
            if done:
                if task.cancelled():
                    # Stopped on purpose by the explicit cancel route: whoever sent the command
                    # is told it did not finish.
                    raise HTTPException(CLIENT_CLOSED_REQUEST, "the command was stopped")
                return task.result()
            if await request.is_disconnected():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
                # Nobody is listening: a status for the access log, never delivered.
                raise HTTPException(CLIENT_CLOSED_REQUEST, "the caller went away")
    except asyncio.CancelledError:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        raise


class GuardMiddleware:
    """Pure ASGI, outside routing and before any body is read or parsed:

    - the bearer token, in constant time — an unauthenticated request gets
      401 without its body ever being received;
    - the request size, enforced while the body streams in (chunked uploads
      included): `SANDBOX_RUNNER_MAX_UPLOAD_BYTES` for `PUT .../files`,
      `SANDBOX_RUNNER_MAX_CALL_BYTES` for `POST .../calls` (a service call's stdin
      document carries the files it may read), `SANDBOX_RUNNER_MAX_JSON_BYTES`
      for everything else; a declared
      Content-Length over it is refused before reading anything.

    The app-wide token dependency stays as a second check.
    """

    def __init__(
        self, app, *, token: str, upload_limit: int, json_limit: int, call_limit: int | None = None
    ) -> None:
        self.app = app
        self._token = token.encode()
        self._upload_limit = upload_limit
        self._json_limit = json_limit
        self._call_limit = call_limit if call_limit is not None else json_limit

    async def _reply(self, send, status_code: int, detail: str, headers=()) -> None:
        body = json.dumps({"detail": detail}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    *headers,
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            # The runner serves no WebSocket (or anything else): refuse the
            # handshake outright, before the app or the token check.
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        headers = dict(scope.get("headers") or [])
        header = headers.get(b"authorization", b"")
        prefix = _BEARER_PREFIX.encode()
        presented = header[len(prefix) :].strip() if header.lower().startswith(prefix) else b""
        if not hmac.compare_digest(presented, self._token):
            logger.warning(
                "sandbox runner: refused a request without a valid bearer token (%s %s)",
                scope.get("method"),
                scope.get("path"),
            )
            await self._reply(send, 401, "unauthorized", [(b"www-authenticate", b"Bearer")])
            return
        is_upload = scope.get("method") == "PUT" and _FILES_PATH.match(scope.get("path", ""))
        is_call = scope.get("method") == "POST" and _CALLS_PATH.match(scope.get("path", ""))
        limit = (
            self._upload_limit if is_upload else self._call_limit if is_call else self._json_limit
        )
        declared = headers.get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            await self._reply(send, 413, f"the request body is larger than {limit} bytes")
            return

        # Read the body here, counting as it streams, and stop at the cap; the
        # app then gets it replayed in one message. Buffering is bounded by
        # the limit — what the route's own `await request.body()` would hold.
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return  # the client went away
            body += message.get("body", b"")
            if len(body) > limit:
                await self._reply(send, 413, f"the request body is larger than {limit} bytes")
                return
            if not message.get("more_body", False):
                break

        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


def create_runner_app(
    *,
    token: str,
    service: SandboxService,
    sweep_interval: float = SANDBOX_LEASE_SWEEP_INTERVAL_SECONDS,
) -> FastAPI:
    """Build the runner's app. *token* is the resolved `SANDBOX_RUNNER_TOKEN`
    (required: a miswired caller is a TypeError, never an open API);
    *service* owns the Docker connection. The app's lifespan runs the lease
    sweep — once at startup, then every *sweep_interval* seconds — and
    closes the Docker connection at shutdown."""
    if not token:
        raise ValueError("the sandbox runner app needs a non-empty token")

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # The egress rules file first, before anything is served: a restart
        # must not leave live sandboxes without their rules.
        # The GPUs the host offers are checked before a request is served: a host
        # whose GPU does not work refuses to start, naming why, never failing a session later.
        try:
            await service.verify_gpus()
        except SandboxRunnerConfigError as exc:
            logger.critical("sandbox runner: refusing to start: %s", exc)
            await service.aclose()
            raise
        await service.networks.refresh_rules()
        await service.adopt_service_sandboxes()
        await service.warn_if_no_swap_limit()
        sweeper = asyncio.create_task(service.sweep_forever(sweep_interval), name="lease_sweep")
        session_sweeper = asyncio.create_task(
            service.sweep_sessions_forever(SANDBOX_SESSION_SWEEP_INTERVAL_SECONDS),
            name="session_sweep",
        )
        try:
            yield
        finally:
            for task in (sweeper, session_sweeper):
                task.cancel()
            for task in (sweeper, session_sweeper):
                with suppress(asyncio.CancelledError):
                    await task
            # Kept-open processes end with the runner (an idle one; a busy one is cancelled).
            with suppress(Exception):
                await asyncio.wait_for(
                    service.sessions.end_all(), SANDBOX_RUNNER_SHUTDOWN_SETTLE_SECONDS
                )
            # A service's daemons get their SIGTERM (the sandboxes that kept them are removed at
            # the next start: nothing would supervise them).
            with suppress(Exception):
                await asyncio.wait_for(
                    service.daemons.stop_all(), SANDBOX_RUNNER_SHUTDOWN_SETTLE_SECONDS
                )
            # Pending call cleanups get a bounded chance to finish.
            with suppress(TimeoutError):
                await asyncio.wait_for(service.settle(), SANDBOX_RUNNER_SHUTDOWN_SETTLE_SECONDS)
            await service.aclose()

    app = FastAPI(
        lifespan=lifespan,
        title="CollHive sandbox runner (internal)",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        dependencies=[Depends(_token_dependency(token))],
    )
    app.add_middleware(
        GuardMiddleware,
        token=token,
        upload_limit=SANDBOX_RUNNER_MAX_UPLOAD_BYTES,
        json_limit=SANDBOX_RUNNER_MAX_JSON_BYTES,
        call_limit=SANDBOX_RUNNER_MAX_CALL_BYTES,
    )

    @app.exception_handler(RequestValidationError)
    async def _invalid(_request: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default answer echoes the offending input back; a call's
        # payload carries the employee's credential, so only where and why.
        errors = [
            {"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")}
            for e in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": errors})

    @app.exception_handler(SandboxGoneError)
    async def _gone(_request: Request, exc: SandboxGoneError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_410_GONE, content={"detail": "sandbox gone"})

    @app.exception_handler(SandboxRequestError)
    async def _refused(_request: Request, exc: SandboxRequestError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"detail": exc.detail})

    @app.exception_handler(DockerUnavailableError)
    async def _no_docker(_request: Request, exc: DockerUnavailableError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.get("/healthz", response_model=HealthResponse)
    async def healthz() -> HealthResponse:
        if await service.reachable():
            host_cpus, host_memory_mib = await service.host_capacity()
            return HealthResponse(
                status="ok",
                docker="reachable",
                runner_id=service.runner_id,
                host_cpus=host_cpus,
                host_memory_mib=host_memory_mib,
                gpus=await service.gpu_report(),
            )
        return HealthResponse(status="degraded", docker="unreachable", runner_id=service.runner_id)

    @app.post("/sandboxes", response_model=SandboxInfo, status_code=201)
    async def create_sandbox(request: CreateSandboxRequest) -> SandboxInfo:
        return await service.create(request)

    @app.get("/sandboxes", response_model=SandboxList)
    async def list_sandboxes() -> SandboxList:
        return SandboxList(sandboxes=await service.list())

    @app.post("/sandboxes/{sandbox_id}/exec", response_model=ExecResponse)
    async def exec_in_sandbox(
        body: ExecRequest, http: Request, sandbox_id: str = Path(pattern=_SANDBOX_ID)
    ) -> ExecResponse:
        # A caller that goes away mid-command (the employee stopped the turn) is a force-stop:
        # the server does not cancel a handler when the client leaves, so the exec is cancelled
        # here, which stops the command (reaped; the daemons are left alone: only the explicit
        # cancel route restarts them). A timeout or the output cap end the command themselves.
        return await cancel_when_disconnected(
            http,
            service.exec(
                sandbox_id,
                body.argv,
                body.timeout,
                **({"stream": body.stream} if body.stream is not None else {}),
                **({"declared": True} if body.declared else {}),
                **({"call_id": body.call_id} if body.call_id is not None else {}),
                **({"stdin": base64.b64decode(body.stdin)} if body.stdin else {}),
                **({"env": body.env} if body.env else {}),
            ),
        )

    @app.post("/sandboxes/{sandbox_id}/exec/{call_id}/cancel", response_model=ExecCancelResponse)
    async def cancel_exec_in_sandbox(
        sandbox_id: str = Path(pattern=_SANDBOX_ID),
        call_id: str = Path(pattern=STREAM_CALL_ID_PATTERN),
    ) -> ExecCancelResponse:
        # The employee's Stop: the command is stopped, the sandbox's daemons restart, and the
        # answer says whether they did. A caller that only disconnects never restarts them.
        return await service.cancel_exec(sandbox_id, call_id)

    @app.post("/sandboxes/{sandbox_id}/calls", response_model=CallResponse)
    async def call_in_sandbox(
        request: CallRequest, sandbox_id: str = Path(pattern=_SANDBOX_ID)
    ) -> CallResponse:
        # One call of a service's code as a per-call uid.
        # 409 `busy` above the sandbox's concurrent-call cap. The payload is
        # never logged.
        return await service.call(sandbox_id, request)

    @app.get("/sandboxes/{sandbox_id}/calls/{call_id}/stream")
    async def stream_of_call(
        sandbox_id: str = Path(pattern=_SANDBOX_ID),
        call_id: str = Path(pattern=STREAM_CALL_ID_PATTERN),
    ) -> StreamingResponse:
        # The live view of a call in flight: JPEG frames and status lines as multipart parts,
        # ending with the call. Looking is not use: it renews no lease.
        stream = service.streams.get(sandbox_id, call_id)
        if stream is None:
            # 410 for a call that is over (or ran with no channel): a viewer that arrives late
            # must stop asking. 404 only for one the runner has not seen (yet).
            if service.streams.was_ended(sandbox_id, call_id):
                raise HTTPException(
                    status.HTTP_410_GONE,
                    {"code": STREAM_ENDED_CODE, "message": "the call has ended"},
                )
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such call in flight")
        viewer = stream.subscribe()
        if viewer is None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {
                    "code": STREAM_VIEWERS_FULL_CODE,
                    "message": "the call's live view has its viewers already",
                },
            )
        return StreamingResponse(
            stream_parts(viewer),
            media_type=MULTIPART_TYPE,
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/sandboxes/{sandbox_id}/daemons/restart", response_model=DaemonList)
    async def restart_daemons(sandbox_id: str = Path(pattern=_SANDBOX_ID)) -> DaemonList:
        # A workspace's daemons restarted on purpose (an administrator's action): the sandbox and
        # its `/work` stay.
        return await service.restart_daemons(sandbox_id)

    @app.get("/sandboxes/{sandbox_id}/daemons", response_model=DaemonList)
    async def list_daemons(sandbox_id: str = Path(pattern=_SANDBOX_ID)) -> DaemonList:
        # A service's daemons: state, restarts, last exit code and log tail. Not a use of the
        # sandbox (the lease is not renewed).
        return await service.list_daemons(sandbox_id)

    @app.get("/sandboxes/{sandbox_id}/sessions", response_model=SessionList)
    async def list_sessions(sandbox_id: str = Path(pattern=_SANDBOX_ID)) -> SessionList:
        # The kept-open processes (labels and times only).
        return await service.list_sessions(sandbox_id)

    @app.delete("/sandboxes/{sandbox_id}/sessions/{key}", response_model=SessionEnded)
    async def end_session(
        sandbox_id: str = Path(pattern=_SANDBOX_ID),
        key: str = Path(pattern=SERVICE_SESSION_KEY_PATTERN),
    ) -> SessionEnded:
        return SessionEnded(ended=int(await service.end_session(sandbox_id, key)))

    @app.get("/sandboxes/{sandbox_id}/stats", response_model=SandboxStats)
    async def sandbox_stats(sandbox_id: str = Path(pattern=_SANDBOX_ID)) -> SandboxStats:
        # One bounded reading; does not renew the lease.
        return await service.stats(sandbox_id)

    @app.get("/sandboxes/{sandbox_id}/processes", response_model=ProcessList)
    async def sandbox_processes(sandbox_id: str = Path(pattern=_SANDBOX_ID)) -> ProcessList:
        # Program names and numbers only; does not renew the lease.
        return await service.processes(sandbox_id)

    @app.get("/sandboxes/{sandbox_id}/files")
    async def read_file(
        sandbox_id: str = Path(pattern=_SANDBOX_ID), path: str = Query()
    ) -> Response:
        data = await service.read_file(sandbox_id, path)
        return Response(content=data, media_type="application/octet-stream")

    @app.get("/sandboxes/{sandbox_id}/files/list", response_model=FileListResponse)
    async def list_files(
        sandbox_id: str = Path(pattern=_SANDBOX_ID), path: str = Query()
    ) -> FileListResponse:
        return await service.list_files(sandbox_id, path)

    @app.put("/sandboxes/{sandbox_id}/files", status_code=204)
    async def write_file(
        request: Request,
        sandbox_id: str = Path(pattern=_SANDBOX_ID),
        path: str = Query(),
        mode: str | None = Query(default=None, pattern=r"^(444|555)$"),
    ) -> Response:
        # The body was already capped while it streamed (GuardMiddleware).
        await service.write_file(sandbox_id, path, await request.body(), mode=mode)
        return Response(status_code=204)

    @app.post("/sandboxes/{sandbox_id}/heartbeat", response_model=HeartbeatResponse)
    async def heartbeat(sandbox_id: str = Path(pattern=_SANDBOX_ID)) -> HeartbeatResponse:
        return await service.heartbeat(sandbox_id)

    @app.delete("/sandboxes/{sandbox_id}", response_model=RemovedResponse)
    async def remove_sandbox(sandbox_id: str = Path(pattern=_SANDBOX_ID)) -> RemovedResponse:
        return RemovedResponse(removed=await service.remove(sandbox_id))

    @app.get("/images", response_model=ImageList)
    async def list_images() -> ImageList:
        return ImageList(images=await service.list_images())

    @app.put("/images/protected", status_code=204)
    async def protect_images(request: ProtectedImagesRequest) -> Response:
        service.protect_images(request.tags)
        return Response(status_code=204)

    @app.post("/images/build", response_model=BuildImageResponse)
    async def build_image(request: BuildImageRequest) -> BuildImageResponse:
        return await service.build_image(request)

    @app.delete("/images/{tag:path}", status_code=204)
    async def remove_image(tag: str) -> Response:
        await service.remove_image(tag)
        return Response(status_code=204)

    @app.delete("/environments/{environment_id}/images", response_model=EnvironmentImagesRemoved)
    async def remove_environment_images(environment_id: UUID) -> EnvironmentImagesRemoved:
        # A UUID or 422: the id lands in a label filter and a tag prefix, so
        # nothing else may reach them. Canonical form, as the backend tags it.
        return await service.remove_environment_images(str(environment_id))

    @app.get("/egress/refusals", response_model=EgressRefusals)
    async def egress_refusals() -> Response:
        # The proxy's report as it wrote it (empty when there is none); not interpreted here.
        return Response(content=await service.egress_refusals(), media_type="application/json")

    @app.get("/service-data", response_model=ServiceDataList)
    async def service_data() -> ServiceDataList:
        return await service.service_data()

    @app.delete("/service-data/{service_id}", response_model=ServiceDataRemoved)
    async def remove_service_data(
        # The id lands in a volume name: the pattern of every id on the wire.
        service_id: str = Path(pattern=ID_PATTERN),
    ) -> ServiceDataRemoved:
        return await service.remove_service_data(service_id)

    return app
