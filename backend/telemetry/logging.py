"""Structured logging utilities.

Provides:
- JsonFormatter: emits one compact JSON object per log record.
- request_id_ctx: ContextVar injected by AccessLogMiddleware and the WebSocket
  handler; automatically included in every record formatted by JsonFormatter.
"""

import json
import logging
import re
from contextvars import ContextVar
from datetime import UTC, datetime

request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)

# Standard LogRecord attributes — excluded from the "extra" pass-through so we
# don't duplicate fields that are already mapped to top-level JSON keys.
_SKIP_FIELDS = frozenset(
    {
        "args",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "message",
        "module",
        "msecs",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)


class JsonFormatter(logging.Formatter):
    """Emit one JSON object per log record to stdout/file."""

    def format(self, record: logging.LogRecord) -> str:
        record.message = record.getMessage()
        payload: dict = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.message,
        }
        rid = request_id_ctx.get()
        if rid:
            payload["request_id"] = rid
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        # Merge any extra={} fields the caller passed to logger.info / logger.debug etc.
        for key, val in record.__dict__.items():
            if key not in _SKIP_FIELDS and not key.startswith("_"):
                payload[key] = val
        return json.dumps(payload, default=str)


# A session token in a URL's query string (uvicorn's own WebSocket access line, a proxy's, a
# request log): `?token=<value>` / `&token=<value>`. The value is cut at `&`, whitespace or a quote.
_TOKEN_QUERY_RE = re.compile(r"""([?&])token=[^&\s"']+""")
_TOKEN_QUERY_REDACTED = r"\1token=[redacted]"
# The same token in a JSON frame (`{"type": "auth", "token": "..."}`), which websockets writes at
# DEBUG level when a server runs with `--log-level debug`.
_TOKEN_JSON_RE = re.compile(r'("token"\s*:\s*")[^"]*')
_TOKEN_JSON_REDACTED = r"\1[redacted]"

# The server and library loggers that write a request line with its URL. A logger's filter runs
# only for records logged ON that logger, so each source is named; the handlers get it too.
_URL_LOGGER_NAMES = (
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "uvicorn.asgi",
    "websockets",
    "websockets.server",
    "websockets.protocol",
    "backend",
)


_FRAME_LOGGER_PREFIXES = ("uvicorn", "websockets")


def redact_token_query(text: str) -> str:
    """*text* with every `token=` query value and JSON `"token"` value replaced by `[redacted]`."""
    return _TOKEN_JSON_RE.sub(
        _TOKEN_JSON_REDACTED, _TOKEN_QUERY_RE.sub(_TOKEN_QUERY_REDACTED, text)
    )


def _redact_arg(arg: object, render_objects: bool) -> object:
    """A log arg with a token redacted; an object (websockets passes its frame object) is
    rendered only to look, and replaced by its redacted text only when it held one."""
    if isinstance(arg, str):
        return redact_token_query(arg)
    if not render_objects or arg is None or isinstance(arg, int | float | bool):
        return arg
    try:
        text = str(arg)
    except Exception:
        return arg
    redacted = redact_token_query(text)
    return redacted if redacted != text else arg


class TokenRedactionFilter(logging.Filter):
    """Redacts a `token=` query value in a record's message and its string args, so a session
    token sent in a URL (the deprecated WebSocket `?token=` form) reaches no log line."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_token_query(record.msg)
        args = record.args
        # Only the server and socket libraries log frames as objects: elsewhere an object arg is
        # left alone (rendering every record's args would cost more than it protects).
        render = record.name.startswith(_FRAME_LOGGER_PREFIXES)
        if isinstance(args, tuple):
            record.args = tuple(_redact_arg(a, render) for a in args)
        elif isinstance(args, dict):
            record.args = {k: _redact_arg(v, render) for k, v in args.items()}
        return True


def install_token_redaction(*handlers: logging.Handler) -> None:
    """Install `TokenRedactionFilter` on the URL-logging loggers and on every given handler."""
    for name in _URL_LOGGER_NAMES:
        target = logging.getLogger(name)
        if not any(isinstance(f, TokenRedactionFilter) for f in target.filters):
            target.addFilter(TokenRedactionFilter())
    for handler in handlers:
        if not any(isinstance(f, TokenRedactionFilter) for f in handler.filters):
            handler.addFilter(TokenRedactionFilter())


def configure_process_logging(default_log_dir) -> None:
    """JSON file + console logging for a non-ASGI process entrypoint.

    Shared by `backend/worker.py` and `backend/sandbox_runner/__main__.py`
    (it was a private copy in worker.py); mirrors
    `backend/main.py`'s `_setup_file_logging`. `LOG_DIR` wins; otherwise
    logs go to *default_log_dir* (`backend/logs`). Every record goes to
    `app.log`; only `backend.*` records go to the console.
    """
    from pathlib import Path

    from backend.constants import DEFAULT_LOG_LEVEL, ENV_LOG_DIR, ENV_LOG_LEVEL, env_str

    log_dir_raw = env_str(ENV_LOG_DIR, "")
    log_dir = Path(log_dir_raw) if log_dir_raw else Path(default_log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)

    level_name = env_str(ENV_LOG_LEVEL, DEFAULT_LOG_LEVEL).upper()
    level = getattr(logging, level_name, None)
    if not isinstance(level, int):
        raise ValueError(
            f"{ENV_LOG_LEVEL}={level_name!r} is not a valid logging level. "
            "Use DEBUG, INFO, WARNING, ERROR, or CRITICAL."
        )

    formatter = JsonFormatter()

    file_handler = logging.FileHandler(log_dir / "app.log")
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(level)
    console_handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    root_logger.addHandler(file_handler)

    logging.getLogger("backend").addHandler(console_handler)
    install_token_redaction(file_handler, console_handler)
