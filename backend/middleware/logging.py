"""HTTP access-log and exception-log middleware / handlers.

AccessLogMiddleware
    Logs one structured JSON line per request with method, path, status,
    duration_ms, and request_id.  Also manages the request_id_ctx ContextVar
    so every log line emitted during the request carries the same correlation ID,
    and reflects X-Request-Id back on the response.

log_http_exception / log_unhandled_exception
    FastAPI exception handler functions (register via app.add_exception_handler).
    log_http_exception: 4xx → WARN, 5xx → ERROR with status + detail.
    log_unhandled_exception: any other Exception → ERROR with full traceback.
    Both call _maybe_log_body to optionally capture the request body when
    LOG_REQUEST_BODIES=true (default off).
"""

import logging
import re
import time
import uuid

from fastapi.exception_handlers import http_exception_handler as _default_http_handler
from starlette.exceptions import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from backend.constants import DEFAULT_LOG_REQUEST_BODIES, ENV_LOG_REQUEST_BODIES, env_bool
from backend.telemetry.logging import request_id_ctx

logger = logging.getLogger(__name__)
ex_logger = logging.getLogger("backend.middleware.exception")

_SKIP_PATHS = frozenset({"/api/health", "/api/metrics"})

# Defence in depth: the setup-token API
# no longer carries the token in the URL at all (POST /api/auth/local/setup
# takes it in the body — backend/api/auth_local.py), so this should never
# fire in practice. Kept anyway as a backstop for the one path shape that
# genuinely still carries a token in a URL — the Next.js setup PAGE itself
# (/setup/{token}, /admin/setup/{token}) — and for any future route that
# reintroduces the pattern. Redacts the segment immediately after the LAST
# "/setup/" in the path, in both the log message and the `path` extra
# field.
_SETUP_TOKEN_PATH_RE = re.compile(r"(/setup/)[^/?]+")


def _redact_path(path: str) -> str:
    return _SETUP_TOKEN_PATH_RE.sub(r"\1<redacted>", path)


# Local-auth routes whose request body is credential-bearing by definition
# (a plaintext password, or a setup token) — never logged even when
# LOG_REQUEST_BODIES=true.
# /api/auth/me/password carries BOTH current_password and new_password in
# plaintext — added here so it cannot fall
# through to the generic opt-in path (this module's own docstring
# claims "(login, change-password)" is covered). Every other route keeps the existing opt-in
# LOG_REQUEST_BODIES behaviour.
# /api/oauth/consents/claim: its body is the MCP OAuth
# consent's one-time claim handle.
_NO_BODY_LOG_PATHS = frozenset(
    {
        "/api/auth/local/login",
        "/api/auth/local/setup",
        "/api/auth/me/password",
        "/api/oauth/consents/claim",
    }
)

# Prefix form for a PARAMETERISED credential-bearing route — the exact-path
# set above can't cover `/api/me/tokens/{mcp_server_id}`. `PUT .../tokens/{id}` carries the
# employee's plaintext
# per-user static credential in the body; a 4xx (404 stale id, 400 wrong
# scope/auth_type, 422 malformed body — all easily reachable, see
# backend.services.me.set_static_credential) used to log it verbatim under
# LOG_REQUEST_BODIES=true. Matched with str.startswith, same "never log this
# shape" posture as the exact-path set, just for a path with a variable
# segment. GET (list) and DELETE carry no body at all, so this only ever
# matters for the PUT.
_NO_BODY_LOG_PREFIXES = ("/api/me/tokens/",)

# `PUT /api/conversations/{id}/draft` (part 2): the body is the
# employee's unsent composer text, which the server stores encrypted - a 422
# (over length) must not write its first 1 KB to the log in plain text.
_CONVERSATION_DRAFT_PATH = re.compile(r"^/api/conversations/[^/]+/draft$")

# `PUT /api/admin/tools/services/{id}/secrets/{name}`: the body is
# the service secret's value, write-only by design - a 4xx must never write it to
# the log.
_SERVICE_SECRET_PATH = re.compile(r"^/api/admin/tools/services/[^/]+/secrets/[^/]+$")


# `PUT /api/admin/system/definition-sources/{id}/token`: the body is a definition
# source's bearer token, write-only by design - a 4xx must never write it to the log.
_DEFINITION_SOURCE_TOKEN_PATH = re.compile(r"^/api/admin/system/definition-sources/[^/]+/token$")


# `PUT /api/admin/system/sandbox-runners/{id}/token`: the body is a sandbox runner's
# access token, write-only by design - a 4xx must never write it to the log.
_SANDBOX_RUNNER_TOKEN_PATH = re.compile(r"^/api/admin/system/sandbox-runners/[^/]+/token$")


class AccessLogMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        if request.scope["type"] == "websocket":
            return await call_next(request)
        if request.url.path in _SKIP_PATHS:
            return await call_next(request)

        rid = request.headers.get("X-Request-Id") or str(uuid.uuid4())
        token = request_id_ctx.set(rid)
        start = time.monotonic()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-Id"] = rid
            return response
        finally:
            duration_ms = int((time.monotonic() - start) * 1000)
            request_id_ctx.reset(token)
            logged_path = _redact_path(str(request.url.path))
            logger.info(
                "%s %s → %d  %dms",
                request.method,
                logged_path,
                status,
                duration_ms,
                extra={
                    "method": request.method,
                    "path": logged_path,
                    "status": status,
                    "duration_ms": duration_ms,
                },
            )


# ---------------------------------------------------------------------------
# Exception handler functions — register with app.add_exception_handler().
# These run inside FastAPI's ExceptionMiddleware, which is inside
# AccessLogMiddleware, so request_id_ctx is already set when they fire.
# ---------------------------------------------------------------------------


async def log_http_exception(request: Request, exc: HTTPException) -> Response:
    """Log every HTTPException at WARN (4xx) or ERROR (5xx), then return the
    standard FastAPI JSON error response."""
    level = logging.WARNING if exc.status_code < 500 else logging.ERROR
    logged_path = _redact_path(str(request.url.path))
    ex_logger.log(
        level,
        "HTTP %d: %s",
        exc.status_code,
        exc.detail,
        extra={
            "status": exc.status_code,
            "detail": str(exc.detail),
            "method": request.method,
            "path": logged_path,
        },
    )
    await _maybe_log_body(request, exc.status_code)
    return await _default_http_handler(request, exc)


async def log_unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
    """Log every unhandled (non-HTTP) exception at ERROR with full traceback."""
    ex_logger.exception(
        "Unhandled exception",
        extra={
            "method": request.method,
            "path": _redact_path(str(request.url.path)),
        },
    )
    await _maybe_log_body(request, 500)
    return JSONResponse({"detail": "Internal server error"}, status_code=500)


async def _maybe_log_body(request: Request, status: int) -> None:
    """Best-effort body log for 4xx/5xx when LOG_REQUEST_BODIES=true.

    Starlette caches request.body() after the first read, so this works for
    JSON / form endpoints. For streaming endpoints where the handler consumed
    the raw stream, body() returns empty and we log a note instead.

    NEVER logs a body for a local-auth route (``_NO_BODY_LOG_PATHS``) —
    those bodies are a plaintext
    password (login, change-password) or a one-time setup token (setup),
    and ``LOG_REQUEST_BODIES=true`` used to log them like any other route.
    Same for a parameterised credential-bearing route (``_NO_BODY_LOG_PREFIXES``)
    — ``PUT /api/me/tokens/{id}`` carries a
    per-user static credential.
    """
    if status < 400:
        return
    path = str(request.url.path)
    if path in _NO_BODY_LOG_PATHS or path.startswith(_NO_BODY_LOG_PREFIXES):
        ex_logger.debug("request_body=(redacted — credential-bearing route)")
        return
    if request.method == "PUT" and _SERVICE_SECRET_PATH.match(path):
        ex_logger.debug("request_body=(redacted — credential-bearing route)")
        return
    if request.method == "PUT" and (
        _DEFINITION_SOURCE_TOKEN_PATH.match(path) or _SANDBOX_RUNNER_TOKEN_PATH.match(path)
    ):
        ex_logger.debug("request_body=(redacted — credential-bearing route)")
        return
    if request.method == "PUT" and _CONVERSATION_DRAFT_PATH.match(path):
        ex_logger.debug("request_body=(redacted — user-content route)")
        return
    if not env_bool(ENV_LOG_REQUEST_BODIES, DEFAULT_LOG_REQUEST_BODIES):
        return
    try:
        body = await request.body()
        if not body:
            ex_logger.debug("request_body=(unavailable — consumed by handler)")
            return
        truncated = body[:1024].decode("utf-8", errors="replace")
        ex_logger.debug("request_body=%s", truncated, extra={"request_body": truncated})
    except Exception:
        pass
