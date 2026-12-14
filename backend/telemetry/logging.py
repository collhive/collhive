"""Structured logging utilities.

Provides:
- JsonFormatter: emits one compact JSON object per log record.
- request_id_ctx: ContextVar injected by AccessLogMiddleware and the WebSocket
  handler; automatically included in every record formatted by JsonFormatter.
"""

import json
import logging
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
