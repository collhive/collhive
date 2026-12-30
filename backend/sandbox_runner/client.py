"""The callers' client for the sandbox runner's API.

Used by the backend and the worker — the one hop to the runner. Every
failure is a typed `SandboxRunnerError`, never a crash and never a raw
transport exception, so a caller (the tool dispatch, the test button)
can turn it into a tool error or a clear admin message and carry on:

- `SandboxRunnerNotConfiguredError` — no runner is configured (an empty
  `sandbox_runners` table and no in-process dev runner): environments report
  "sandbox runner not configured".
- `SandboxRunnerUnavailableError` — connection refused, a TLS verification
  failure, a timeout, a 5xx, or a body that is not what the API returns.
- `SandboxRunnerAuthError` — a 401/403: the two sides disagree on
  `SANDBOX_RUNNER_TOKEN`.
- `SandboxGoneClientError` — a 410: the sandbox is gone.
- `SandboxImageMissingClientError` — `POST /sandboxes` 404 with the
  `image_missing` code: the image is not on the Docker host (any other 404
  is a `SandboxRunnerRequestError`).
- `SandboxEgressUnavailableClientError` / `SandboxNetworkPoolExhaustedClientError`
  — `POST /sandboxes` with `internet_access` answered 409 with the
  `egress_unavailable` / `network_pool_exhausted` code (both are
  `SandboxRunnerRequestError`s).
- `SandboxBusyClientError` — `POST /sandboxes/{id}/calls` answered 409 `busy`:
  the service sandbox is running its `max_concurrent_calls` (wait, retry).
- `SandboxRunnerRequestError` — any other 4xx, carrying the API's detail.

An `https://` runner is verified against its own CA bundle (the runner row's
`tls_ca`) when it has one, else the system trust store; verification is never
turned off. There is one client per RUNNER, from
`get_runner_client(endpoint)`: the endpoint (address, decrypted token, CA) comes
from the runner's row (`backend/services/sandbox_runners.py`); this module never
reads the environment and has no "the" runner. The orchestrator
loop (`backend/orchestrator.py`) builds images, runs tests and reconciles
sessions through it; the chat path's environment tools
(`backend/environments/dispatch.py`) run their commands through it.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import ssl
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, TypeVar
from urllib.parse import quote
from uuid import UUID

import httpx2
from pydantic import BaseModel, ValidationError

from backend.constants import (
    DEFAULT_SANDBOX_CPUS,
    DEFAULT_SANDBOX_MEMORY_MIB,
    DEFAULT_SANDBOX_WORK_MIB,
    DEFAULT_SERVICE_CALL_NPROC,
    ENVIRONMENT_BUILD_TIMEOUT_SECONDS,
    SANDBOX_RUNNER_BUILD_TIMEOUT_MARGIN_SECONDS,
    SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS,
    SANDBOX_RUNNER_CONNECT_TIMEOUT_SECONDS,
    SANDBOX_RUNNER_EXEC_CANCEL_REQUEST_SECONDS,
    SANDBOX_RUNNER_EXEC_MARGIN_SECONDS,
    SANDBOX_RUNNER_FILE_REQUEST_EXTRA_SECONDS,
    SANDBOX_RUNNER_HEALTH_TIMEOUT_SECONDS,
    SANDBOX_RUNNER_INSPECT_TIMEOUT_SECONDS,
    SANDBOX_RUNNER_NOT_CONFIGURED_MESSAGE,
    SERVICE_CALL_CLIENT_MARGIN_SECONDS,
    SERVICE_DAEMON_READY_TIMEOUT_MAX_SECONDS,
    WORKSPACE_DAEMON_FILE_WAIT_SECONDS,
    EnvironmentGpu,
)
from backend.sandbox_runner.schemas import (
    BUSY_CODE,
    DAEMON_NOT_READY_CODE,
    EGRESS_UNAVAILABLE_CODE,
    GPU_BUSY_CODE,
    GPU_UNAVAILABLE_CODE,
    IMAGE_MISSING_CODE,
    NETWORK_POOL_EXHAUSTED_CODE,
    SESSION_BUSY_CODE,
    BuildImageRequest,
    BuildImageResponse,
    CallRequest,
    CallResponse,
    CreateSandboxRequest,
    DaemonInfo,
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
    SessionInfo,
    SessionList,
    StreamSpec,
)

logger = logging.getLogger(__name__)

_M = TypeVar("_M", bound=BaseModel)


class SandboxRunnerError(Exception):
    """Base of every runner client failure; `str()` is safe to show an admin."""


class SandboxRunnerNotConfiguredError(SandboxRunnerError):
    def __init__(self) -> None:
        super().__init__(SANDBOX_RUNNER_NOT_CONFIGURED_MESSAGE)


class SandboxRunnerUnavailableError(SandboxRunnerError):
    """The runner could not be reached or answered with a server error."""


class SandboxRunnerAuthError(SandboxRunnerError):
    """The runner refused this caller's token."""


class SandboxGoneClientError(SandboxRunnerError):
    """The sandbox does not exist any more (the runner's 410 "sandbox gone")."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"The sandbox is gone: {detail}")


class SandboxImageMissingClientError(SandboxRunnerError):
    """`POST /sandboxes` answered 404: the environment's image is not on the
    Docker host (never built, or removed by the runner's unused-image
    prune). The caller marks the image gone and rebuilds."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"The environment's image is not on the Docker host: {detail}")


class SandboxRunnerRequestError(SandboxRunnerError):
    """The runner refused the request itself (a 4xx other than auth)."""

    def __init__(self, status_code: int, detail: str, body: Any = None) -> None:
        super().__init__(f"The sandbox runner refused the request ({status_code}): {detail}")
        self.status_code = status_code
        self.detail = detail
        # The parsed JSON body (None when it was not JSON): a structured
        # `detail` such as the image-missing code lives here.
        self.body = body


class SandboxEgressUnavailableClientError(SandboxRunnerRequestError):
    """`POST /sandboxes` with `internet_access` refused (409
    `egress_unavailable`): the runner has no usable egress proxy. `str()` is
    the runner's own "Internet access needs the egress proxy: …" line."""

    def __init__(self, message: str, body: Any = None) -> None:
        super().__init__(409, message, body)
        self.args = (message,)

    def __str__(self) -> str:
        return self.detail


class SandboxNetworkPoolExhaustedClientError(SandboxRunnerRequestError):
    """`POST /sandboxes` with `internet_access` refused (409
    `network_pool_exhausted`): no free per-sandbox subnet is left."""

    def __init__(self, message: str, body: Any = None) -> None:
        super().__init__(409, message, body)
        self.args = (message,)

    def __str__(self) -> str:
        return self.detail


class SandboxBusyClientError(SandboxRunnerRequestError):
    """`POST /sandboxes/{id}/calls` refused (409 `busy`): the service's
    sandbox already runs its `max_concurrent_calls`. Nothing ran."""

    def __init__(self, message: str, body: Any = None) -> None:
        super().__init__(409, message, body)
        self.args = (message,)

    def __str__(self) -> str:
        return self.detail


class SandboxRunnerPredatesNprocClientError(SandboxRunnerRequestError):
    """`POST /sandboxes` refused a service with threads per call: the runner
    predates the setting and rejects the field as unknown. `str()` says what to do."""

    def __init__(self, runner_name: str | None, body: Any = None) -> None:
        who = f"The sandbox runner «{runner_name}»" if runner_name else "The sandbox runner"
        message = (
            f"{who} predates threads per call; update it to run a service with more than 64 "
            "threads per call."
        )
        super().__init__(422, message, body)
        self.args = (message,)

    def __str__(self) -> str:
        return self.detail


def _names_call_nproc(body: Any) -> bool:
    """Whether a 422 body says ``call_nproc`` is an unknown field (``extra_forbidden``): what a
    runner that predates the setting answers. A current runner's range error is another type."""
    detail = body.get("detail") if isinstance(body, dict) else None
    if not isinstance(detail, list):
        return False
    for item in detail:
        loc = item.get("loc") if isinstance(item, dict) else None
        if (
            isinstance(loc, list)
            and loc
            and loc[-1] == "call_nproc"
            and item.get("type") == "extra_forbidden"
        ):
            return True
    return False


class SandboxRunnerPredatesStorageClientError(SandboxRunnerRequestError):
    """`POST /sandboxes` refused a service with a data folder: the runner predates it and
    rejects the field as unknown. The sandbox is never started without the folder (the service
    would run with no data). `str()` says what to do."""

    def __init__(self, runner_name: str | None, body: Any = None) -> None:
        who = f"The sandbox runner «{runner_name}»" if runner_name else "The sandbox runner"
        message = f"{who} predates the persistent data folder; update it to run this service."
        super().__init__(422, message, body)
        self.args = (message,)

    def __str__(self) -> str:
        return self.detail


def _names_storage(body: Any) -> bool:
    """Whether a 422 body says a service's ``storage`` is an unknown field (``extra_forbidden``):
    what a runner that predates the data folder answers."""
    detail = body.get("detail") if isinstance(body, dict) else None
    if not isinstance(detail, list):
        return False
    for item in detail:
        loc = item.get("loc") if isinstance(item, dict) else None
        if (
            isinstance(loc, list)
            and loc
            and loc[-1] == "storage"
            and item.get("type") == "extra_forbidden"
        ):
            return True
    return False


class SandboxDaemonNotReadyClientError(SandboxRunnerRequestError):
    """`POST /sandboxes/{id}/calls` refused (409 `daemon_not_ready`): a daemon of the service is
    not ready in time, or keeps exiting (`state` is `exhausted`). Nothing ran. `str()` is
    "daemon <name> not ready: ..."; *log_tail* is the end of the daemon's output; *states* what
    every daemon of the sandbox was doing."""

    def __init__(
        self,
        message: str,
        *,
        daemon: str,
        state: str,
        log_tail: str,
        states: dict[str, str],
        body: Any = None,
    ) -> None:
        super().__init__(409, message, body)
        self.args = (message,)
        self.daemon = daemon
        self.state = state
        self.log_tail = log_tail
        self.states = states

    def __str__(self) -> str:
        return self.detail


class SandboxRunnerPredatesDaemonsClientError(SandboxRunnerRequestError):
    """`POST /sandboxes` refused a service with daemons: the runner predates them and rejects
    the field as unknown. The sandbox is never started without its daemons. `str()` says what to
    do."""

    def __init__(self, runner_name: str | None, body: Any = None) -> None:
        who = f"The sandbox runner «{runner_name}»" if runner_name else "The sandbox runner"
        message = f"{who} predates service daemons; update it to run this service."
        super().__init__(422, message, body)
        self.args = (message,)

    def __str__(self) -> str:
        return self.detail


class SandboxRunnerPredatesSecretStdinClientError(SandboxRunnerRequestError):
    """`POST /sandboxes/{id}/exec` refused a call with a secret: the runner predates the exec
    request's `stdin` and rejects the field as unknown. The command is never run without its
    secret (and the secret is never put anywhere else). `str()` says what to do."""

    def __init__(self, runner_name: str | None, body: Any = None) -> None:
        who = f"The sandbox runner «{runner_name}»" if runner_name else "The sandbox runner"
        message = (
            f"{who} predates tools that take a secret; update the sandbox runner to run this tool."
        )
        super().__init__(422, message, body)
        self.args = (message,)

    def __str__(self) -> str:
        return self.detail


class SandboxRunnerPredatesSettingsClientError(SandboxRunnerRequestError):
    """`POST /sandboxes/{id}/exec` refused a call with settings: the runner predates the exec
    request's `env` and rejects the field as unknown. The command is never run without its
    settings. `str()` says what to do."""

    def __init__(self, runner_name: str | None, body: Any = None) -> None:
        who = f"The sandbox runner «{runner_name}»" if runner_name else "The sandbox runner"
        message = (
            f"{who} predates tools that take settings; update the sandbox runner to run this tool."
        )
        super().__init__(422, message, body)
        self.args = (message,)

    def __str__(self) -> str:
        return self.detail


class SandboxRunnerPredatesProxyEnvClientError(SandboxRunnerRequestError):
    """`POST /sandboxes` refused a context API 3 service: the runner predates the egress proxy
    variables and rejects `proxy_env` as unknown. The sandbox is never started without them (the
    service would run differently from what it was written for). `str()` says what to do."""

    def __init__(self, runner_name: str | None, body: Any = None) -> None:
        who = f"The sandbox runner «{runner_name}»" if runner_name else "The sandbox runner"
        message = (
            f"{who} predates the egress proxy variables of services; update it to run this service."
        )
        super().__init__(422, message, body)
        self.args = (message,)

    def __str__(self) -> str:
        return self.detail


def _names_proxy_env(body: Any) -> bool:
    """Whether a 422 body says a service's ``proxy_env`` is an unknown field
    (``extra_forbidden``): what a runner that predates the proxy variables answers."""
    detail = body.get("detail") if isinstance(body, dict) else None
    if not isinstance(detail, list):
        return False
    return any(
        isinstance(item, dict)
        and isinstance(item.get("loc"), list)
        and item["loc"][-1:] == ["proxy_env"]
        and item.get("type") == "extra_forbidden"
        for item in detail
    )


def _call_exclusions(request: CallRequest) -> set[str] | None:
    """What a call request leaves out of its JSON: the fields it does not use, so a call with no
    session and no skipped daemon is the request it always was, byte for byte."""
    out = set()
    if request.session is None:
        out.add("session")
    if not request.skip_daemons:
        out.add("skip_daemons")
    if request.stream is None:
        out.add("stream")
    return out or None


def _names_exec_field(body: Any, name: str) -> bool:
    """Whether a 422 body says an exec request's field *name* is unknown (``extra_forbidden``):
    what a runner that predates it answers."""
    detail = body.get("detail") if isinstance(body, dict) else None
    if not isinstance(detail, list):
        return False
    return any(
        isinstance(item, dict)
        and isinstance(item.get("loc"), list)
        and item["loc"][-1:] == [name]
        and item.get("type") == "extra_forbidden"
        for item in detail
    )


def _names_exec_stdin(body: Any) -> bool:
    """Whether a 422 body says an exec request's ``stdin`` is an unknown field
    (``extra_forbidden``): what a runner that predates a secret on stdin answers."""
    detail = body.get("detail") if isinstance(body, dict) else None
    if not isinstance(detail, list):
        return False
    return any(
        isinstance(item, dict)
        and isinstance(item.get("loc"), list)
        and item["loc"][-1:] == ["stdin"]
        and item.get("type") == "extra_forbidden"
        for item in detail
    )


def _names_daemons(body: Any) -> bool:
    """Whether a 422 body says a service's ``daemons`` is an unknown field (``extra_forbidden``):
    what a runner that predates daemons answers."""
    detail = body.get("detail") if isinstance(body, dict) else None
    if not isinstance(detail, list):
        return False
    for item in detail:
        loc = item.get("loc") if isinstance(item, dict) else None
        if (
            isinstance(loc, list)
            and loc
            and loc[-1] == "daemons"
            and item.get("type") == "extra_forbidden"
        ):
            return True
    return False


class SandboxRunnerPredatesSizesClientError(SandboxRunnerRequestError):
    """`POST /sandboxes` refused a sandbox with a size: the runner predates
    sandbox sizes and rejects the field as unknown. `str()` says what to do."""

    def __init__(self, runner_name: str | None, body: Any = None) -> None:
        who = f"The sandbox runner «{runner_name}»" if runner_name else "The sandbox runner"
        message = f"{who} predates sandbox sizes; update it."
        super().__init__(422, message, body)
        self.args = (message,)

    def __str__(self) -> str:
        return self.detail


_SIZE_FIELD_NAMES = ("cpus", "memory_mib", "work_mib")


def _names_size_field(body: Any) -> bool:
    """Whether a 422 body says a sandbox size field is an unknown one (``extra_forbidden``: the
    top-level ``cpus`` / ``memory_mib`` / ``work_mib`` of an environment sandbox, or a service's
    ``cpus``): what a runner that predates sandbox sizes answers. A current runner's range error
    is another type."""
    detail = body.get("detail") if isinstance(body, dict) else None
    if not isinstance(detail, list):
        return False
    for item in detail:
        loc = item.get("loc") if isinstance(item, dict) else None
        if (
            isinstance(loc, list)
            and loc
            and loc[-1] in _SIZE_FIELD_NAMES
            and item.get("type") == "extra_forbidden"
        ):
            return True
    return False


class SandboxGpuBusyClientError(SandboxRunnerRequestError):
    """`POST /sandboxes` for a GPU sandbox refused (409 `gpu_busy`): every matching
    GPU on the runner is held by a running sandbox. `str()` is the runner's own line."""

    def __init__(self, message: str, body: Any = None) -> None:
        super().__init__(409, message, body)
        self.args = (message,)

    def __str__(self) -> str:
        return self.detail


class SandboxGpuUnavailableClientError(SandboxRunnerRequestError):
    """`POST /sandboxes` for a GPU sandbox refused (409 `gpu_unavailable`): the
    runner offers no GPU of that kind, or its runtime cannot hand one out."""

    def __init__(self, message: str, body: Any = None) -> None:
        super().__init__(409, message, body)
        self.args = (message,)

    def __str__(self) -> str:
        return self.detail


class SandboxRunnerPredatesGpuClientError(SandboxRunnerRequestError):
    """`POST /sandboxes` refused a GPU sandbox: the runner predates GPU sandboxes
    and rejects the field as unknown. `str()` says what to do."""

    def __init__(
        self, runner_name: str | None, body: Any = None, *, intel_only: bool = False
    ) -> None:
        who = f"The sandbox runner «{runner_name}»" if runner_name else "The sandbox runner"
        # A runner that knows GPUs but not Intel rejects the value, not the field.
        what = "Intel GPUs" if intel_only else "GPU sandboxes"
        message = f"{who} predates {what}; update it."
        super().__init__(422, message, body)
        self.args = (message,)

    def __str__(self) -> str:
        return self.detail


def _names_gpu_field(body: Any, error_type: str = "extra_forbidden") -> bool:
    """Whether a 422 body says the top-level ``gpu`` is an unknown field (``extra_forbidden``):
    what a runner that predates GPU sandboxes answers. With ``literal_error``: the value is not
    one it knows (a runner that predates Intel GPUs). Only on the ``gpu`` field."""
    detail = body.get("detail") if isinstance(body, dict) else None
    if not isinstance(detail, list):
        return False
    for item in detail:
        loc = item.get("loc") if isinstance(item, dict) else None
        if isinstance(loc, list) and loc and loc[-1] == "gpu" and item.get("type") == error_type:
            return True
    return False


def _json_or_none(response: httpx2.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _detail(response: httpx2.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:200] or response.reason_phrase
    if isinstance(body, dict) and "detail" in body:
        return str(body["detail"])[:200]
    return str(body)[:200]


def _is_tls_failure(exc: BaseException) -> bool:
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, ssl.SSLError) or "CERTIFICATE_VERIFY_FAILED" in str(seen):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


class SandboxSessionBusyClientError(SandboxBusyClientError):
    """A session call waited its whole timeout behind the same employee's
    previous request in the same kept process: the container is not full, that one request is
    still running."""


# A file tool's request: the runner may first wait for the daemons, then do the operation.
_FILE_REQUEST_TIMEOUT_SECONDS = (
    WORKSPACE_DAEMON_FILE_WAIT_SECONDS
    + SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS
    + SANDBOX_RUNNER_FILE_REQUEST_EXTRA_SECONDS
)


def _create_body(request: CreateSandboxRequest) -> dict[str, Any]:
    """The create request as sent. An absent rule stays absent, so a request without one is
    byte-for-byte what it was before egress rules; the threads per call are sent
    only when they are not the default 64, so a runner that predates the setting (it refuses an
    unknown field) still serves every ordinary service."""
    body = request.model_dump(
        exclude={name for name in ("egress", "service") if getattr(request, name) is None} or None
    )
    service = body.get("service")
    # The data folder is sent only when the service has one (the field is absent, not null,
    # otherwise), so a runner that predates it still serves every service without.
    if service is not None and service.get("storage") is None:
        service.pop("storage", None)
    elif service is not None and service["storage"].get("unlock") is False:
        # `unlock` (a hook call's writable folder) likewise only when set.
        del service["storage"]["unlock"]
    # The daemons likewise: absent, never null, when the service declares none.
    if service is not None and service.get("daemons") is None:
        service.pop("daemons", None)
    if service is not None and not service.get("proxy_env"):
        service.pop("proxy_env", None)
    if service is not None and service.get("call_nproc") == DEFAULT_SERVICE_CALL_NPROC:
        del service["call_nproc"]
    # The sandbox size is sent only where it differs from today's, so a
    # runner that predates sizes still serves every record that leaves them unset.
    if service is not None and service.get("cpus") == DEFAULT_SANDBOX_CPUS:
        del service["cpus"]
    # The workspace's daemons likewise: absent, never null, when it has none.
    if not body.get("daemons"):
        body.pop("daemons", None)
    # Their start stdin (the secret settings) likewise: only when there is some.
    if not body.get("daemon_stdin"):
        body.pop("daemon_stdin", None)
    if not body.get("daemon_env"):
        body.pop("daemon_env", None)
    # The GPU is sent only when an environment asks for one.
    if body.get("gpu") == EnvironmentGpu.NONE:
        del body["gpu"]
    for name, today in (
        ("cpus", DEFAULT_SANDBOX_CPUS),
        ("memory_mib", DEFAULT_SANDBOX_MEMORY_MIB),
        ("work_mib", DEFAULT_SANDBOX_WORK_MIB),
    ):
        if body.get(name) == today:
            del body[name]
    return body


@dataclass
class ExecStop:
    """The employee's Stop of one command: *wanted* says (when the call is cancelled) whether the
    cancellation is that Stop and not a shutdown or an automation's end; *call_id* names the
    command to the runner; *daemons_restarted* is what the runner answered (never assumed)."""

    wanted: Callable[[], bool]
    call_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    daemons_restarted: bool = False


class OpenedStream:
    """A live view stream the runner is serving (``SandboxRunnerClient.open_stream``): its content
    type (the multipart boundary is in it) and the body as it arrives. Close it when done."""

    def __init__(
        self, http: httpx2.AsyncClient, response: httpx2.Response, content_type: str
    ) -> None:
        self._http = http
        self._response = response
        self.content_type = content_type

    def chunks(self) -> AsyncIterator[bytes]:
        return self._response.aiter_bytes()

    async def aclose(self) -> None:
        try:
            await self._response.aclose()
        finally:
            await self._http.aclose()


def _as_not_ready(exc: SandboxRunnerRequestError) -> SandboxRunnerRequestError:
    """*exc* itself, or the `daemon_not_ready` error it is."""
    return _daemon_not_ready(exc) or exc


def _daemon_not_ready(exc: SandboxRunnerRequestError) -> SandboxDaemonNotReadyClientError | None:
    """The 409 `daemon_not_ready` a runner answers when a call cannot run because a daemon is not
    ready (or will not run again), else None."""
    detail = exc.body.get("detail") if isinstance(exc.body, dict) else None
    if not (
        exc.status_code == 409
        and isinstance(detail, dict)
        and detail.get("code") == DAEMON_NOT_READY_CODE
    ):
        return None
    listed = detail.get("daemons")
    return SandboxDaemonNotReadyClientError(
        str(detail.get("message", "")),
        daemon=str(detail.get("daemon", "")),
        state=str(detail.get("state", "")),
        log_tail=str(detail.get("log_tail", "")),
        states={
            str(d.get("name")): str(d.get("state"))
            for d in (listed if isinstance(listed, list) else [])
            if isinstance(d, dict)
        },
        body=exc.body,
    )


class SandboxRunnerClient:
    """A thin client over the runner's API. One short-lived connection per call."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        ca_file: str | None = None,
        ca_pem: str | None = None,
        name: str | None = None,
        check_note: str = "",
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        # The runner's display name, so a failure names WHICH runner ("The Render
        # box runner is not reachable ..."); None for an unnamed client (the tests').
        self._label = f"{name} runner" if name else "sandbox runner"
        self._runner_name = name
        # What the last health check said, appended to an unreachable message.
        self._check_note = check_note
        # Verification is always on: a private CA bundle (a file, or the PEM text of a runner's
        # row), else the system store.
        self._verify: ssl.SSLContext | bool = True
        if ca_pem:
            self._verify = ssl.create_default_context(cadata=ca_pem)
        elif ca_file:
            self._verify = ssl.create_default_context(cafile=ca_file)
        # The test seam: an `httpx2.MockTransport` or an `ASGITransport`
        # over the real app. Production passes nothing.
        self._transport = transport

    async def _send(
        self,
        method: str,
        path: str,
        *,
        timeout: float,
        json: Any = None,
        content: bytes | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx2.Response:
        """One call; every failure is a typed `SandboxRunnerError`."""
        try:
            async with httpx2.AsyncClient(
                base_url=self._base_url,
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=httpx2.Timeout(timeout, connect=SANDBOX_RUNNER_CONNECT_TIMEOUT_SECONDS),
                verify=self._verify,
                transport=self._transport,
            ) as http:
                response = await http.request(
                    method, path, json=json, content=content, params=params
                )
        except httpx2.TimeoutException as exc:
            raise SandboxRunnerUnavailableError(
                f"The {self._label} did not answer {method} {path} in time.{self._check_note}"
            ) from exc
        except httpx2.TransportError as exc:
            if _is_tls_failure(exc):
                raise SandboxRunnerUnavailableError(
                    f"The {self._label}'s TLS certificate could not be verified "
                    f"(check the runner's certificate authority).{self._check_note}"
                ) from exc
            raise SandboxRunnerUnavailableError(
                f"The {self._label} is not reachable ({type(exc).__name__}).{self._check_note}"
            ) from exc
        if response.status_code in (401, 403):
            logger.error(
                "the %s refused this caller's token (%d): the token set for it here differs "
                "from the runner's own SANDBOX_RUNNER_TOKEN",
                self._label,
                response.status_code,
            )
            raise SandboxRunnerAuthError(
                f"The {self._label} refused this caller's credentials "
                "(the access token set for it differs from the runner's own)."
            )
        if response.status_code >= 500:
            raise SandboxRunnerUnavailableError(
                f"The {self._label} failed ({response.status_code}): {_detail(response)}"
            )
        if response.status_code == 410:
            raise SandboxGoneClientError(_detail(response))
        if response.status_code >= 400:
            raise SandboxRunnerRequestError(
                response.status_code, _detail(response), _json_or_none(response)
            )
        return response

    async def _request(self, method: str, path: str, *, timeout: float, **kwargs: Any) -> Any:
        response = await self._send(method, path, timeout=timeout, **kwargs)
        try:
            return response.json()
        except ValueError as exc:
            raise SandboxRunnerUnavailableError(
                f"The {self._label} answered with a body that is not JSON."
            ) from exc

    async def _model(self, model: type[_M], method: str, path: str, **kwargs: Any) -> _M:
        body = await self._request(method, path, **kwargs)
        try:
            return model.model_validate(body)
        except ValidationError as exc:
            raise SandboxRunnerUnavailableError(
                f"The {self._label}'s answer to {method} {path} was not understood."
            ) from exc

    async def health(self) -> HealthResponse:
        body = await self._request("GET", "/healthz", timeout=SANDBOX_RUNNER_HEALTH_TIMEOUT_SECONDS)
        try:
            return HealthResponse.model_validate(body)
        except ValidationError as exc:
            raise SandboxRunnerUnavailableError(
                f"The {self._label}'s health answer was not understood."
            ) from exc

    # -- images --

    async def build_image(self, request: BuildImageRequest) -> BuildImageResponse:
        """Build an environment's image; answers when the build has finished
        (a failed build is a `BuildImageResponse` with `outcome="failed"`)."""
        return await self._model(
            BuildImageResponse,
            "POST",
            "/images/build",
            json=request.model_dump(exclude=None if request.daemons else {"daemons"}),
            timeout=ENVIRONMENT_BUILD_TIMEOUT_SECONDS + SANDBOX_RUNNER_BUILD_TIMEOUT_MARGIN_SECONDS,
        )

    async def remove_image(self, tag: str) -> None:
        """Remove an environment image. `SandboxRunnerRequestError` 404 (no
        such image) or 409 (a container still uses it) for the caller to judge."""
        await self._send(
            "DELETE",
            f"/images/{quote(tag, safe='/:')}",
            timeout=SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS,
        )

    async def remove_environment_images(
        self, environment_id: UUID, *, timeout: float = SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS
    ) -> EnvironmentImagesRemoved:
        """Remove every image of a deleted environment: how many
        were removed, and how many a container still uses (left for the
        prune). Nothing to remove is `0, 0`, never an error."""
        return await self._model(
            EnvironmentImagesRemoved,
            "DELETE",
            f"/environments/{environment_id}/images",
            timeout=timeout,
        )

    async def egress_refusals(
        self, *, timeout: float = SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS
    ) -> EgressRefusals:
        """The egress proxy's report of the host names a rule with a report key refused (a
        workspace's site allowlist), as it wrote it: empty when it has written none. A runner
        that predates the route answers 404 (a request error)."""
        return await self._model(EgressRefusals, "GET", "/egress/refusals", timeout=timeout)

    async def list_service_data(
        self, *, timeout: float = SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS
    ) -> ServiceDataList:
        """This runner's service-data volumes: the bytes each holds (None until measured), the
        limit its sandbox runs under, and whether its folder is locked (read-only for calls). A
        runner that predates the route answers 404 (a request error)."""
        return await self._model(ServiceDataList, "GET", "/service-data", timeout=timeout)

    async def remove_service_data(
        self, service_id: UUID, *, timeout: float = SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS
    ) -> ServiceDataRemoved:
        """Remove a deleted service's data volume: `removed` is whether one existed. The
        runner refuses (409) while a container still has it mounted; a service with no volume
        is `removed: false`, never an error."""
        return await self._model(
            ServiceDataRemoved,
            "DELETE",
            f"/service-data/{service_id}",
            timeout=timeout,
        )

    # -- sandboxes (used by the test job and sessions) --

    async def create_sandbox(self, request: CreateSandboxRequest) -> SandboxInfo:
        """`SandboxImageMissingClientError` when the image is not on the host."""
        try:
            return await self._model(
                SandboxInfo,
                "POST",
                "/sandboxes",
                # An absent rule stays absent, so a request without one is
                # byte-for-byte what it was before egress rules.
                json=_create_body(request),
                timeout=SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS,
            )
        except SandboxRunnerRequestError as exc:
            if exc.status_code == 422 and _names_call_nproc(exc.body):
                raise SandboxRunnerPredatesNprocClientError(self._runner_name, exc.body) from exc
            if exc.status_code == 422 and _names_gpu_field(exc.body):
                raise SandboxRunnerPredatesGpuClientError(self._runner_name, exc.body) from exc
            if exc.status_code == 422 and _names_gpu_field(exc.body, "literal_error"):
                raise SandboxRunnerPredatesGpuClientError(
                    self._runner_name, exc.body, intel_only=True
                ) from exc
            if exc.status_code == 422 and _names_storage(exc.body):
                raise SandboxRunnerPredatesStorageClientError(self._runner_name, exc.body) from exc
            if exc.status_code == 422 and _names_daemons(exc.body):
                raise SandboxRunnerPredatesDaemonsClientError(self._runner_name, exc.body) from exc
            if exc.status_code == 422 and _names_exec_field(exc.body, "daemon_stdin"):
                raise SandboxRunnerPredatesSettingsClientError(self._runner_name, exc.body) from exc
            if exc.status_code == 422 and _names_proxy_env(exc.body):
                raise SandboxRunnerPredatesProxyEnvClientError(self._runner_name, exc.body) from exc
            if exc.status_code == 422 and _names_size_field(exc.body):
                raise SandboxRunnerPredatesSizesClientError(self._runner_name, exc.body) from exc
            # Only the runner's own image-missing answer — never a bare 404
            # (a wrong URL prefix, an older runner): that one stays a request
            # error, not a reason for a rebuild.
            detail = exc.body.get("detail") if isinstance(exc.body, dict) else None
            if (
                exc.status_code == 404
                and isinstance(detail, dict)
                and detail.get("code") == IMAGE_MISSING_CODE
            ):
                raise SandboxImageMissingClientError(str(detail.get("message", ""))) from exc
            if exc.status_code == 409 and isinstance(detail, dict):
                message = str(detail.get("message", ""))
                if detail.get("code") == EGRESS_UNAVAILABLE_CODE:
                    raise SandboxEgressUnavailableClientError(message, exc.body) from exc
                if detail.get("code") == NETWORK_POOL_EXHAUSTED_CODE:
                    raise SandboxNetworkPoolExhaustedClientError(message, exc.body) from exc
                # The runner says "this runner"; the caller knows its name.
                named = (
                    message.replace("this runner", f"«{self._runner_name}»")
                    if self._runner_name
                    else message
                )
                if detail.get("code") == GPU_BUSY_CODE:
                    raise SandboxGpuBusyClientError(named, exc.body) from exc
                if detail.get("code") == GPU_UNAVAILABLE_CODE:
                    raise SandboxGpuUnavailableClientError(named, exc.body) from exc
            raise

    async def protect_images(self, tags: list[str]) -> None:
        """Tell the runner which image tags its unused-image prune must keep
        (replaces the whole set). A runner without the route answers 404:
        `SandboxRunnerRequestError` for the caller to judge."""
        await self._send(
            "PUT",
            "/images/protected",
            json=ProtectedImagesRequest(tags=tags).model_dump(),
            timeout=SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS,
        )

    async def list_images(self) -> set[str]:
        """The `collhive-env/...` tags on the Docker host."""
        body = await self._model(
            ImageList, "GET", "/images", timeout=SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS
        )
        return set(body.images)

    async def exec(
        self,
        sandbox_id: str,
        argv: list[str],
        timeout: float,
        stream: StreamSpec | None = None,
        *,
        declared: bool = False,
        stop: ExecStop | None = None,
        daemons: bool = False,
        stdin: bytes | None = None,
        env: Mapping[str, str] | None = None,
    ) -> ExecResponse:
        """Run a command. *env*: extra variables for this one command (a workspace's ordinary
        settings, ``COLLHIVE_SETTING_<NAME>``), sent only when given and never logged; a runner
        that predates them is refused with a message saying so
        (`SandboxRunnerPredatesSettingsClientError`). *stdin*: what it reads on stdin (a declared
        tool's secret inputs),
        sent only when given so every other request is what it always was; a runner that
        predates them is refused with a message saying so
        (`SandboxRunnerPredatesSecretStdinClientError`),
        and the value is never logged. With *stream* it may stream a live view (the response's
        `stream` says
        what it did); without, the request is what it always was, byte for byte. *declared*: a
        declared tool's call, which a daemon that will not run again refuses
        (`SandboxDaemonNotReadyClientError`); `exec` and the file tools pass False. A
        sandbox with daemons answers 409 `daemon_not_ready` too when one is not ready in time.
        Cancelling this call closes the connection, which stops the command (the runner reaps what
        it left) but never restarts the daemons: only a *stop* (the employee's Stop, see
        `ExecStop`) tells the runner to. *daemons*: the sandbox has some, so the first command may
        first wait for them (the request's own time allows it)."""
        request = ExecRequest(
            argv=argv,
            timeout=timeout,
            stream=stream,
            declared=declared,
            call_id=None if stop is None else stop.call_id,
            stdin=base64.b64encode(stdin).decode() if stdin else None,
            env=dict(env) if env else None,
        )
        excluded = {"stream"} if stream is None else set()
        if not env:
            excluded.add("env")
        if not declared:
            excluded.add("declared")
        if stop is None:
            excluded.add("call_id")
        if not stdin:
            excluded.add("stdin")
        send = self._model(
            ExecResponse,
            "POST",
            f"/sandboxes/{sandbox_id}/exec",
            json=request.model_dump(exclude=excluded or None),
            timeout=timeout
            + SANDBOX_RUNNER_EXEC_MARGIN_SECONDS
            # A session's first command waits for the daemons to be ready before it runs.
            + (SERVICE_DAEMON_READY_TIMEOUT_MAX_SECONDS if daemons else 0.0),
        )
        try:
            if stop is None:
                return await send
            return await self._exec_stoppable(sandbox_id, send, stop)
        except SandboxRunnerRequestError as exc:
            not_ready = _daemon_not_ready(exc)
            if not_ready is not None:
                raise not_ready from exc
            if stdin and exc.status_code == 422 and _names_exec_stdin(exc.body):
                raise SandboxRunnerPredatesSecretStdinClientError(self._runner_name, None) from exc
            if env and exc.status_code == 422 and _names_exec_field(exc.body, "env"):
                raise SandboxRunnerPredatesSettingsClientError(self._runner_name, None) from exc
            raise

    async def _exec_stoppable(
        self, sandbox_id: str, send: Awaitable[ExecResponse], stop: ExecStop
    ) -> ExecResponse:
        """The exec request, run as a task of its own so that, when this call is cancelled and
        the caller says it is the employee's Stop (`stop.wanted()`), the runner is told so
        BEFORE the connection closes: a bare disconnect stops the command but never restarts
        the sandbox's daemons. The answer is recorded in *stop*."""
        task = asyncio.ensure_future(send)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                if stop.wanted():
                    await asyncio.shield(self._cancel_exec(sandbox_id, stop))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            raise

    async def _cancel_exec(self, sandbox_id: str, stop: ExecStop) -> None:
        try:
            answer = await self._model(
                ExecCancelResponse,
                "POST",
                f"/sandboxes/{sandbox_id}/exec/{stop.call_id}/cancel",
                timeout=SANDBOX_RUNNER_EXEC_CANCEL_REQUEST_SECONDS,
            )
        except (SandboxRunnerError, TimeoutError, OSError):
            logger.warning("could not tell the runner to stop a command", exc_info=True)
            return
        stop.daemons_restarted = answer.daemons_restarted

    async def open_stream(self, sandbox_id: str, call_id: str) -> OpenedStream:
        """Open the live view of a call in flight (``GET /sandboxes/{id}/calls/{call_id}/stream``):
        `SandboxRunnerRequestError` 404 when the call is not in flight (unknown or finished) and
        409 (``stream_viewers_full``) when it has its viewers. The body is read with
        ``chunks()`` until the call ends; the caller closes the stream."""
        http = httpx2.AsyncClient(
            base_url=self._base_url,
            headers={"Authorization": f"Bearer {self._token}"},
            # No read timeout: a quiet call sends nothing for a while; the caller bounds the view.
            timeout=httpx2.Timeout(None, connect=SANDBOX_RUNNER_CONNECT_TIMEOUT_SECONDS),
            verify=self._verify,
            transport=self._transport,
        )
        path = f"/sandboxes/{quote(sandbox_id, safe='')}/calls/{quote(call_id, safe='')}/stream"
        try:
            response = await http.send(http.build_request("GET", path), stream=True)
        except httpx2.TransportError as exc:
            await http.aclose()
            raise SandboxRunnerUnavailableError(
                f"The {self._label} is not reachable ({type(exc).__name__}).{self._check_note}"
            ) from exc
        if response.status_code >= 400:
            try:
                await response.aread()
                if response.status_code in (401, 403):
                    raise SandboxRunnerAuthError(
                        f"The {self._label} refused this caller's credentials."
                    )
                if response.status_code >= 500:
                    raise SandboxRunnerUnavailableError(
                        f"The {self._label} failed ({response.status_code})."
                    )
                if response.status_code == 410:
                    raise SandboxGoneClientError(_detail(response))
                raise SandboxRunnerRequestError(
                    response.status_code, _detail(response), _json_or_none(response)
                )
            finally:
                await response.aclose()
                await http.aclose()
        return OpenedStream(http, response, response.headers.get("content-type", ""))

    async def call(self, sandbox_id: str, request: CallRequest) -> CallResponse:
        """One call of a service's code. `SandboxBusyClientError`
        when the sandbox is at its concurrent-call cap, `SandboxGoneClientError`
        when it is gone. The request carries the employee's credential: it is
        sent, never logged or put in an error."""
        try:
            return await self._model(
                CallResponse,
                "POST",
                f"/sandboxes/{sandbox_id}/calls",
                # A call with no session is the request it always was, byte for byte (a runner
                # that predates sessions refuses a field it does not know).
                json=request.model_dump(exclude=_call_exclusions(request)),
                # A session call may wait its turn behind the same key's previous request
                # (at most its timeout) before it runs (at most its timeout).
                timeout=request.timeout_seconds * (2 if request.session is not None else 1)
                + SERVICE_CALL_CLIENT_MARGIN_SECONDS,
            )
        except SandboxRunnerRequestError as exc:
            detail = exc.body.get("detail") if isinstance(exc.body, dict) else None
            if (
                exc.status_code == 409
                and isinstance(detail, dict)
                and detail.get("code") == SESSION_BUSY_CODE
            ):
                raise SandboxSessionBusyClientError(
                    str(detail.get("message", "")), exc.body
                ) from exc
            not_ready = _daemon_not_ready(exc)
            if not_ready is not None:
                raise not_ready from exc
            if (
                exc.status_code == 409
                and isinstance(detail, dict)
                and detail.get("code") == BUSY_CODE
            ):
                raise SandboxBusyClientError(str(detail.get("message", "")), exc.body) from exc
            raise

    async def restart_daemons(self, sandbox_id: str) -> list[DaemonInfo]:
        """Restart a sandbox's daemons only (the sandbox and its `/work` stay): the admin's
        "Restart background processes". Returns them as they are right after the restart, not yet
        ready. `SandboxGoneClientError` when the sandbox is gone; a 409 `no_daemons`
        (`SandboxRunnerRequestError`) when it has none."""
        body = await self._model(
            DaemonList,
            "POST",
            f"/sandboxes/{sandbox_id}/daemons/restart",
            timeout=SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS,
        )
        return body.daemons

    async def list_daemons(self, sandbox_id: str) -> list[DaemonInfo]:
        """A service sandbox's daemons: state, restart count, last exit code and the tail of the
        daemon's output. Empty for a sandbox without any. `SandboxGoneClientError` when the
        sandbox is gone. Reading does not keep the sandbox alive."""
        body = await self._model(
            DaemonList,
            "GET",
            f"/sandboxes/{sandbox_id}/daemons",
            timeout=SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS,
        )
        return body.daemons

    async def list_sessions(self, sandbox_id: str) -> list[SessionInfo]:
        """The kept-open processes of a service sandbox: their labels and
        times, never a credential. `SandboxGoneClientError` when it is gone."""
        body = await self._model(
            SessionList,
            "GET",
            f"/sandboxes/{sandbox_id}/sessions",
            timeout=SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS,
        )
        return body.sessions

    async def end_session(self, sandbox_id: str, key: str) -> bool:
        """End one kept-open process (after its running request). False when there is none
        with this key."""
        body = await self._model(
            SessionEnded,
            "DELETE",
            f"/sandboxes/{sandbox_id}/sessions/{key}",
            timeout=SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS,
        )
        return bool(body.ended)

    async def write_file(
        self, sandbox_id: str, path: str, data: bytes, *, mode: int | None = None
    ) -> None:
        """Write *data* to *path* under `/work`. *mode* (0o444 or 0o555, an octal permission set
        on the new file; None: the umask's) is how a service's helper files are placed read-only,
        executable only when declared. A runner older than the parameter ignores it."""
        params = {"path": path}
        if mode is not None:
            params["mode"] = f"{mode:o}"
        try:
            await self._send(
                "PUT",
                f"/sandboxes/{sandbox_id}/files",
                params=params,
                content=data,
                timeout=_FILE_REQUEST_TIMEOUT_SECONDS,
            )
        except SandboxRunnerRequestError as exc:
            raise _as_not_ready(exc) from exc

    async def read_file(self, sandbox_id: str, path: str) -> bytes:
        try:
            response = await self._send(
                "GET",
                f"/sandboxes/{sandbox_id}/files",
                params={"path": path},
                timeout=_FILE_REQUEST_TIMEOUT_SECONDS,
            )
        except SandboxRunnerRequestError as exc:
            raise _as_not_ready(exc) from exc
        return response.content

    async def list_files(self, sandbox_id: str, path: str) -> FileListResponse:
        """The regular files directly in directory *path* under `/work`
        `SandboxRunnerRequestError` 404 when the directory does not
        exist."""
        try:
            return await self._model(
                FileListResponse,
                "GET",
                f"/sandboxes/{sandbox_id}/files/list",
                params={"path": path},
                timeout=_FILE_REQUEST_TIMEOUT_SECONDS,
            )
        except SandboxRunnerRequestError as exc:
            raise _as_not_ready(exc) from exc

    async def list_sandboxes(self) -> list[SandboxInfo]:
        """Every CollHive sandbox on the Docker host, with its lease (the
        session reconcile)."""
        body = await self._model(
            SandboxList, "GET", "/sandboxes", timeout=SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS
        )
        return body.sandboxes

    async def sandbox_stats(self, sandbox_id: str) -> SandboxStats:
        """CPU, memory and workspace disk use of a running sandbox;
        `SandboxGoneClientError` when it is gone. Does not renew the
        lease."""
        return await self._model(
            SandboxStats,
            "GET",
            f"/sandboxes/{sandbox_id}/stats",
            timeout=SANDBOX_RUNNER_INSPECT_TIMEOUT_SECONDS,
        )

    async def sandbox_processes(self, sandbox_id: str) -> ProcessList:
        """The sandbox's processes by program name; never a
        command line. `SandboxGoneClientError` when it is gone."""
        return await self._model(
            ProcessList,
            "GET",
            f"/sandboxes/{sandbox_id}/processes",
            timeout=SANDBOX_RUNNER_INSPECT_TIMEOUT_SECONDS,
        )

    async def heartbeat(self, sandbox_id: str) -> HeartbeatResponse:
        """Renew the sandbox's lease; `SandboxGoneClientError` when it is gone."""
        return await self._model(
            HeartbeatResponse,
            "POST",
            f"/sandboxes/{sandbox_id}/heartbeat",
            timeout=SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS,
        )

    async def remove_sandbox(self, sandbox_id: str) -> bool:
        body = await self._model(
            RemovedResponse,
            "DELETE",
            f"/sandboxes/{sandbox_id}",
            timeout=SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS,
        )
        return body.removed


@dataclass(frozen=True)
class RunnerEndpoint:
    """Everything a caller needs to reach ONE runner: its address, the decrypted
    token, the PEM of its private CA (None: the system trust store), its display name for
    messages and the row's ``updated_at`` (the cache key: an edit builds a new client). Built by
    ``backend/services/sandbox_runners.py`` from a ``sandbox_runners`` row, or from the
    in-process dev runner (``runner_id`` None, the implicit default)."""

    runner_id: UUID | None
    name: str
    base_url: str
    token: str = field(repr=False)
    ca_pem: str | None = None
    updated_at: datetime | None = None
    #: " (last checked 2 minutes ago: <error>)" when the stored check failed, else "".
    check_note: str = ""


_clients: dict[RunnerEndpoint, SandboxRunnerClient] = {}


def get_runner_client(
    runner: RunnerEndpoint,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> SandboxRunnerClient:
    """The client for *runner*: its address, token and CA, cached per endpoint (the runner id and
    ``updated_at`` are part of it) so a repeated call does not rebuild the TLS context, and an
    edit (a new token, a new CA) takes effect on the next call. The runner is a REQUIRED
    argument: no caller can reach "the" runner, only one it names
    (``test_no_runner_client_without_a_runner``)."""
    if transport is not None:
        return _build(runner, transport)
    cached = _clients.get(runner)
    if cached is None:
        # One client per runner: an edit (a new token, a new CA) is a new key, and the runner's
        # earlier ones are dropped.
        for stale in [k for k in _clients if k.runner_id == runner.runner_id]:
            del _clients[stale]
        cached = _clients[runner] = _build(runner, None)
    return cached


def _build(
    runner: RunnerEndpoint, transport: httpx2.AsyncBaseTransport | None
) -> SandboxRunnerClient:
    return SandboxRunnerClient(
        runner.base_url,
        runner.token,
        ca_pem=runner.ca_pem,
        name=runner.name,
        check_note=runner.check_note,
        transport=transport,
    )
